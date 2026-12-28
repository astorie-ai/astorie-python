// In-memory fake of the native /v1 business API (docs/api-platform/API_V0_1_DRAFT.md).
//
// `createMock()` returns `handle(request) -> response` with no I/O, so tests can drive
// it with a fake clock. src/server.mjs wraps it in an HTTP server. Job progress is
// computed lazily from the clock on every request; there are no timers.
import { createHash, randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { capabilitiesModel, loadCatalog, publicModel } from './catalog.mjs';

const ASSETS = {
  png: { type: 'image/png', bytes: readFileSync(new URL('../assets/mock.png', import.meta.url)) },
  mp4: { type: 'video/mp4', bytes: readFileSync(new URL('../assets/mock.mp4', import.meta.url)) },
};

// Prompt tokens. They are matched anywhere in the JSON of `input`.
export const TOKENS = {
  queueFull: '__queue_full__', // first submit per Idempotency-Key -> 429 queue_full
  unavailable: '__unavailable__', // first submit per Idempotency-Key -> 503 service_unavailable
  fail: '__fail__', // accepted, then failed: generation_failed, retryable
  bad: '__bad__', // accepted, then failed: invalid_input, not retryable
  contentPolicy: '__content_policy__', // accepted, then failed: content_policy
  genTimeout: '__gen_timeout__', // accepted, then failed: timeout, retryable
  timeout: '__timeout__', // accepted, stays running until canceled
  recovery: '__recovery__', // running goes back to queued (wait_reason recovery) once, then succeeds
};

const DEFAULTS = {
  apiKey: 'sk_test_mock',
  balance: '10.000000',
  perRequestSpendLimit: '1.000000',
  stepMs: 1500,
  retryAfterSeconds: 2,
  quoteTtlSeconds: 300,
  waitingTimeoutSeconds: 900,
  maxActiveJobs: 2,
  maxWaitingJobs: 20,
};

// ---------- small helpers ----------

const MONEY_RE = /^(0|[1-9]\d*)\.\d{6}$/;
// Length in Unicode characters, as JSON Schema counts it (an emoji is one, not two).
const chars = (v) => [...v].length;
const INPUT_RETENTION_DAYS = 7;
const FETCH_WINDOW_HOURS = 24;

// Request envelopes (OpenAPI JobCreate / QuoteCreate / FileCreate; additionalProperties: false).
const ENVELOPES = {
  job: {
    model: (v) => typeof v === 'string' && v.length > 0,
    input: (v) => v !== null && typeof v === 'object' && !Array.isArray(v),
    quote_id: (v) => typeof v === 'string' && /^quo_[A-Za-z0-9_-]+$/.test(v),
    client_reference_id: (v) => typeof v === 'string' && chars(v) >= 1 && chars(v) <= 128,
    capability_version: (v) => typeof v === 'string' && v.length > 0,
    max_charge_amount: (v) => typeof v === 'string' && MONEY_RE.test(v),
    pricing_mode: (v) => v === 'current' || v === 'quoted',
  },
  quote: {
    model: (v) => typeof v === 'string' && v.length > 0,
    input: (v) => v !== null && typeof v === 'object' && !Array.isArray(v),
    funding_source: (v) => v === 'api_wallet',
    capability_version: (v) => typeof v === 'string' && v.length > 0,
  },
  file: {
    filename: (v) => typeof v === 'string' && chars(v) >= 1 && chars(v) <= 255,
    mime_type: (v) => typeof v === 'string' && /^(image|video|audio)\/[\w.+-]+$/.test(v),
    size_bytes: (v) => Number.isInteger(v) && v >= 1,
  },
};
// D11: uploaded inputs are deleted 7 days after upload, and a provider fetch needs a
// 24-hour window. The mock checks this at submit only; the contract also rechecks at
// dispatch, which only matters for a job that waits in the account queue while its
// upload crosses that line.
const retentionOk = (file, t) => t <= file.uploadedAt + (INPUT_RETENTION_DAYS * 24 - FETCH_WINDOW_HOURS) * 3600_000;

const REQUIRED = { job: ['model', 'input'], quote: ['model', 'input', 'funding_source'], file: ['filename', 'mime_type', 'size_bytes'] };

// Unknown top-level fields are rejected, never ignored. That includes webhook fields,
// which are not implemented (§7: explicit unsupported-feature response).
function checkEnvelope(kind, body) {
  const rules = ENVELOPES[kind];
  for (const key of Object.keys(body)) {
    if (!Object.hasOwn(rules, key)) {
      const isWebhook = /webhook|callback/i.test(key);
      throw new ApiError(400, 'invalid_request', isWebhook ? `${key}: webhooks are not supported.` : `${key} is not a supported field.`, {
        details: [{ field: key, reason: isWebhook ? 'unsupported_feature' : 'unsupported_field' }],
      });
    }
  }
  for (const key of REQUIRED[kind]) {
    if (body[key] === undefined) throw new ApiError(400, 'invalid_request', `${key} is required.`, { details: [{ field: key, reason: 'required' }] });
  }
  for (const [key, ok] of Object.entries(rules)) {
    if (body[key] !== undefined && !ok(body[key])) {
      throw new ApiError(400, 'invalid_request', `${key} is not valid.`, { details: [{ field: key, reason: 'invalid_value' }] });
    }
  }
}
const toMicros = (s) => {
  const [whole, frac] = s.split('.');
  return Number(whole) * 1_000_000 + Number(frac);
};
const fmt = (micros) => {
  const sign = micros < 0 ? '-' : '';
  const abs = Math.abs(micros);
  return `${sign}${Math.trunc(abs / 1_000_000)}.${String(abs % 1_000_000).padStart(6, '0')}`;
};
const iso = (ms) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z');
const rid = (prefix) => `${prefix}_${randomBytes(8).toString('hex')}`;

function canonical(value) {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value && typeof value === 'object') {
    const keys = Object.keys(value).filter((k) => value[k] !== undefined).sort();
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonical(value[k])}`).join(',')}}`;
  }
  return JSON.stringify(value);
}
const sha256 = (s) => createHash('sha256').update(s).digest('hex');

class ApiError extends Error {
  constructor(status, code, message, { retryable = false, details = [], retryAfterSeconds, jobId } = {}) {
    super(message);
    Object.assign(this, { status, code, retryable, details, retryAfterSeconds, jobId });
  }
}
const invalidInput = (field, reason, message) =>
  new ApiError(400, 'invalid_input', message, { details: [{ field, reason }] });

// ---------- input validation (the JSON Schema subset the catalog uses) ----------

function checkMediaReference(value, field, ctx) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw invalidInput(field, 'invalid_type', `${field} must be an object.`);
  }
  const hasFile = value.file_id !== undefined;
  const hasUrl = value.url !== undefined;
  if (hasFile === hasUrl) throw invalidInput(field, 'invalid_reference', `${field} needs exactly one of file_id or url.`);
  if (hasUrl) {
    let url;
    try {
      url = new URL(value.url);
    } catch {
      throw invalidInput(`${field}.url`, 'invalid_url', `${field}.url is not a valid URL.`);
    }
    if (url.protocol !== 'https:' || url.username || url.password) {
      throw invalidInput(`${field}.url`, 'invalid_url', `${field}.url must be a public https URL without credentials.`);
    }
  } else {
    const file = ctx.files.get(value.file_id);
    if (!file || file.status !== 'uploaded') {
      throw invalidInput(`${field}.file_id`, 'unknown_file', `${field}.file_id is not an uploaded file.`);
    }
    if (!retentionOk(file, ctx.now())) {
      throw invalidInput(`${field}.file_id`, 'insufficient_retention', `${field}.file_id expires too soon to be used; upload it again.`);
    }
  }
}

function checkValue(schema, value, field, ctx) {
  if (schema['x-media-reference']) return checkMediaReference(value, field, ctx);
  const typeOk = {
    string: typeof value === 'string',
    integer: Number.isInteger(value),
    number: typeof value === 'number',
    boolean: typeof value === 'boolean',
    array: Array.isArray(value),
    object: value !== null && typeof value === 'object' && !Array.isArray(value),
  }[schema.type];
  if (schema.type && !typeOk) throw invalidInput(field, 'invalid_type', `${field} must be of type ${schema.type}.`);
  if (schema.const !== undefined && value !== schema.const) {
    throw invalidInput(field, 'unsupported_value', `${field} must be ${JSON.stringify(schema.const)}.`);
  }
  if (schema.enum && !schema.enum.includes(value)) {
    throw invalidInput(field, 'unsupported_value', `${field} must be one of ${schema.enum.join(', ')}.`);
  }
  if (schema.minLength !== undefined && value.trim().length < schema.minLength) {
    throw invalidInput(field, 'too_short', `${field} must not be empty.`);
  }
  if (schema.minimum !== undefined && value < schema.minimum) {
    throw invalidInput(field, 'out_of_range', `${field} must be at least ${schema.minimum}.`);
  }
  if (schema.maximum !== undefined && value > schema.maximum) {
    throw invalidInput(field, 'out_of_range', `${field} must be at most ${schema.maximum}.`);
  }
  if (schema.type === 'array' && schema.items) value.forEach((v, i) => checkValue(schema.items, v, `${field}[${i}]`, ctx));
  if (schema.type === 'object' && schema.properties) {
    for (const key of schema.required ?? []) {
      if (value[key] === undefined) throw invalidInput(`${field}.${key}`, 'required', `${field}.${key} is required.`);
    }
    for (const [key, v] of Object.entries(value)) {
      const sub = Object.hasOwn(schema.properties, key) ? schema.properties[key] : undefined;
      if (sub) checkValue(sub, v, `${field}.${key}`, ctx);
      else if (schema.additionalProperties === false) {
        throw invalidInput(`${field}.${key}`, 'unsupported_field', `${field}.${key} is not supported by this model.`);
      }
    }
  }
}

// ---------- the mock ----------

export function createMock(options = {}) {
  const cfg = { ...DEFAULTS, ...Object.fromEntries(Object.entries(options).filter(([, v]) => v !== undefined)) };
  const now = cfg.now ?? Date.now;
  // extraModels: extra catalog entries for tests (e.g. IDs with reserved URL characters).
  const models = [...loadCatalog(), ...(options.extraModels ?? [])];
  const modelById = new Map(models.map((m) => [m.id, m]));

  let state;
  function reset(overrides = {}) {
    for (const field of ['balance', 'per_request_spend_limit']) {
      const v = overrides[field];
      if (v !== undefined && !(v === null && field !== 'balance') && !(typeof v === 'string' && MONEY_RE.test(v))) {
        throw new ApiError(400, 'invalid_request', `${field} must be a six-decimal USD string such as "10.000000".`);
      }
    }
    if (overrides.balance !== undefined) cfg.balance = overrides.balance;
    if (overrides.per_request_spend_limit !== undefined) cfg.perRequestSpendLimit = overrides.per_request_spend_limit;
    const t = now();
    state = {
      bootAt: t,
      account: {
        id: 'acct_mock_owner',
        status: 'enabled',
        perRequestSpendLimit: cfg.perRequestSpendLimit,
      },
      ledger: [],
      jobs: new Map(),
      quotes: new Map(),
      files: new Map(),
      receipts: new Map(), // job Idempotency-Key -> receipt
      fileReceipts: new Map(), // file Idempotency-Key -> { intent, response }
      consumedFaults: new Set(),
      slotFreeAt: 0,
      seq: 0,
    };
    addLedger(t, { kind: 'fund', amount: toMicros(cfg.balance), dAvail: toMicros(cfg.balance), dRes: 0, source: 'payment', sourceRef: 'ord_mock_seed', orderId: 'ord_mock_seed' });
  }

  function addLedger(t, { kind, amount, dAvail, dRes, source, sourceRef, jobId = null, orderId = null }) {
    state.seq += 1;
    state.ledger.push({
      id: `led_mock_${state.seq}`,
      account_id: state.account.id,
      sequence: state.seq,
      operation_id: `op_mock_${kind}_${state.seq}`,
      kind,
      currency: 'USD',
      amount: fmt(amount),
      delta_available: fmt(dAvail),
      delta_reserved: fmt(dRes),
      delta_frozen: '0.000000',
      delta_debt: '0.000000',
      source,
      source_reference: sourceRef,
      job_id: jobId,
      order_id: orderId,
      funding_lot_id: 'lot_mock_paid_1',
      reversal_of: null,
      created_at: iso(t),
    });
  }

  const sumLedger = (field) => state.ledger.reduce((acc, e) => acc + toMicros(e[field].replace('-', '')) * (e[field].startsWith('-') ? -1 : 1), 0);
  const available = () => sumLedger('delta_available');
  const reserved = () => sumLedger('delta_reserved');

  // ----- job lifecycle -----

  const isTerminal = (job) => ['succeeded', 'failed', 'canceled'].includes(job.status);
  const isActive = (job) => job.sent && !isTerminal(job);
  const activeCount = () => [...state.jobs.values()].filter(isActive).length;
  const waitingJobs = () => [...state.jobs.values()].filter((j) => j.status === 'queued' && !j.sent);

  function plannedOutcome(input) {
    const text = JSON.stringify(input);
    if (text.includes(TOKENS.timeout)) return { kind: 'hang' };
    if (text.includes(TOKENS.fail)) return { kind: 'failed', error: { code: 'generation_failed', message: 'The generation failed.', retryable: true } };
    if (text.includes(TOKENS.bad)) return { kind: 'failed', error: { code: 'invalid_input', message: 'The provider rejected the input.', retryable: false } };
    if (text.includes(TOKENS.contentPolicy)) return { kind: 'failed', error: { code: 'content_policy', message: 'The request was blocked by the content policy.', retryable: false } };
    if (text.includes(TOKENS.genTimeout)) return { kind: 'failed', error: { code: 'timeout', message: 'The generation timed out.', retryable: true } };
    return { kind: 'succeeded', recover: text.includes(TOKENS.recovery) };
  }

  function transition(job, t, changes) {
    Object.assign(job, changes);
    job.version += 1;
    job.updatedAt = t;
  }

  function settle(job, t, { charge }) {
    const amount = job.accepted;
    if (charge) {
      job.billing = { reserved: 0, charged: amount, released: 0, state: 'settled' };
      addLedger(t, { kind: 'capture', amount, dAvail: 0, dRes: -amount, source: 'api_job', sourceRef: job.id, jobId: job.id });
    } else {
      job.billing = { reserved: 0, charged: 0, released: amount, state: 'released' };
      addLedger(t, { kind: 'release', amount, dAvail: amount, dRes: -amount, source: 'api_job', sourceRef: job.id, jobId: job.id });
    }
    if (job.sent) state.slotFreeAt = Math.max(state.slotFreeAt, t);
  }

  function dispatch(job, t) {
    job.sent = true;
    job.runAt = t + cfg.stepMs;
  }

  function nextEvent(job) {
    if (isTerminal(job)) return Infinity;
    if (job.status === 'cancel_requested') return job.cancelAt;
    if (job.status === 'running') return job.finishAt;
    if (job.sent) return job.runAt;
    if (activeCount() < cfg.maxActiveJobs) return Math.max(job.createdAt, state.slotFreeAt);
    return job.waitingExpiresAt;
  }

  function applyEvent(job, t) {
    if (job.status === 'cancel_requested') {
      transition(job, t, { status: 'canceled', waitReason: null });
      // Before dispatch the full pre-debit is refunded; after dispatch it is charged.
      settle(job, t, { charge: job.sent });
    } else if (job.status === 'running') {
      if (job.outcome.recover && !job.recovered) {
        // A gateway retry before a terminal outcome: status moves back to queued.
        job.recovered = true;
        transition(job, t, { status: 'queued', waitReason: 'recovery' });
        job.runAt = t + cfg.stepMs;
      } else if (job.outcome.kind === 'succeeded') {
        transition(job, t, { status: 'succeeded' });
        settle(job, t, { charge: true });
      } else {
        transition(job, t, { status: 'failed', error: job.outcome.error });
        settle(job, t, { charge: false });
      }
    } else if (job.sent) {
      transition(job, t, { status: 'running', waitReason: null });
      job.finishAt = job.outcome.kind === 'hang' ? Infinity : t + 2 * cfg.stepMs;
    } else if (activeCount() < cfg.maxActiveJobs) {
      transition(job, t, { waitReason: 'provider_capacity', waitingExpiresAt: null });
      dispatch(job, t);
    } else {
      transition(job, t, {
        status: 'failed',
        waitReason: null,
        waitingExpiresAt: null,
        error: { code: 'queue_expired', message: 'The account waiting period expired before dispatch.', retryable: false },
      });
      settle(job, t, { charge: false });
    }
  }

  // Replay every due event in time order, so capacity hand-offs happen when slots free up.
  function tick() {
    const t = now();
    for (;;) {
      let due = null;
      let dueAt = Infinity;
      for (const job of state.jobs.values()) {
        const at = nextEvent(job);
        if (at < dueAt) [due, dueAt] = [job, at];
      }
      if (!due || dueAt > t) return;
      applyEvent(due, dueAt);
    }
  }

  function projectJob(job, baseUrl) {
    const assets =
      job.status === 'succeeded'
        ? Array.from({ length: job.outputCount }, (_, i) => {
            const ext = job.mediaType === 'video' ? 'mp4' : 'png';
            return { id: `file_${job.id}_${i}`, type: job.mediaType, mime_type: ASSETS[ext].type, url: `${baseUrl}/mock-assets/${job.id}/${i}.${ext}` };
          })
        : [];
    return {
      api_version: 'v1',
      object: 'job',
      id: job.id,
      account_id: state.account.id,
      model: job.model.id,
      model_revision: job.model.model_revision,
      sku_id: job.model.sku_id,
      status: job.status,
      version: job.version,
      client_reference_id: job.clientReferenceId,
      wait_reason: job.waitReason,
      output: { availability: job.status === 'succeeded' ? 'available' : 'not_ready', assets },
      error: job.error ? { ...job.error, details: [] } : null,
      billing: {
        currency: 'USD',
        quote_id: job.quote?.id ?? null,
        policy_version: job.model.policy_version,
        list_amount: fmt(job.accepted),
        discount_percent: 0,
        quoted_amount: job.quote ? job.quote.quoted_amount : null,
        reserved_amount: fmt(job.billing.reserved),
        charged_amount: fmt(job.billing.charged),
        released_amount: fmt(job.billing.released),
        reversed_amount: '0.000000',
        state: job.billing.state,
        accepted_max_charge_amount: fmt(job.accepted),
        pricing_mode: job.pricingMode,
      },
      reconciliation: { state: 'none', reason: null, started_at: null, resolved_at: null },
      created_at: iso(job.createdAt),
      updated_at: iso(job.updatedAt),
      links: { self: `/v1/jobs/${job.id}`, cancel: `/v1/jobs/${job.id}/cancel` },
      acceptance_pricing: {
        currency: 'USD',
        pricing_mode: job.pricingMode,
        authorized_max_charge_amount: fmt(job.authorized),
        accepted_max_charge_amount: fmt(job.accepted),
        reserved_amount: fmt(job.accepted),
        price_version: job.quote ? job.quote.price_version : job.model.pricing.price_version,
        model_revision: job.model.model_revision,
      },
      waiting_expires_at: job.waitingExpiresAt ? iso(job.waitingExpiresAt) : null,
    };
  }

  function projectQuote(q) {
    const status = q.status === 'open' && now() >= Date.parse(q.expires_at) ? 'expired' : q.status;
    return { ...q, status };
  }

  // ----- route handlers -----

  function priceFor(model, input) {
    const count = Number.isInteger(input.output_count) ? input.output_count : model.output_count;
    return { amount: toMicros(model.pricing.amount) * count, count };
  }

  function resolveModel(id) {
    if (typeof id !== 'string' || !id) throw new ApiError(400, 'invalid_request', 'model is required.', { details: [{ field: 'model', reason: 'required' }] });
    const model = modelById.get(id);
    if (!model) throw new ApiError(403, 'model_not_available', 'This model is not available to the account.', { details: [{ field: 'model', reason: 'not_available' }] });
    return model;
  }

  function validateInput(model, body) {
    if (!body.input || typeof body.input !== 'object' || Array.isArray(body.input)) {
      throw new ApiError(400, 'invalid_request', 'input must be an object.', { details: [{ field: 'input', reason: 'required' }] });
    }
    // A model that publishes no capability_version cannot match any supplied pin.
    if (body.capability_version !== undefined && body.capability_version !== model.capability_version) {
      throw invalidInput('capability_version', 'mismatch', 'capability_version does not match the published model.');
    }
    checkValue(model.input_schema, body.input, 'input', { files: state.files, now });
    // output_count drives price and asset count, so it is checked for every model.
    const count = body.input.output_count;
    if (count !== undefined && !(Number.isInteger(count) && count >= 1 && count <= 16)) {
      throw invalidInput('input.output_count', 'out_of_range', 'input.output_count must be an integer from 1 to 16.');
    }
  }

  function createQuote(body) {
    checkEnvelope('quote', body);
    const model = resolveModel(body.model);
    validateInput(model, body);
    const t = now();
    const { amount, count } = priceFor(model, body.input);
    const quote = {
      api_version: 'v1',
      object: 'quote',
      id: rid('quo'),
      account_id: state.account.id,
      status: 'open',
      model: model.id,
      model_revision: model.model_revision,
      sku_id: model.sku_id,
      input_sha256: sha256(canonical(body.input)),
      asset_ids: [],
      currency: 'USD',
      list_amount: fmt(amount),
      discount_percent: 0,
      quoted_amount: fmt(amount),
      max_charge_amount: fmt(amount),
      unit: model.pricing.unit,
      unit_count: count,
      funding_source: 'api_wallet',
      price_version: model.pricing.price_version,
      policy_version: model.policy_version,
      created_at: iso(t),
      expires_at: iso(t + cfg.quoteTtlSeconds * 1000),
      consumed_by_job_id: null,
    };
    state.quotes.set(quote.id, quote);
    return { status: 201, body: quote };
  }

  // Admission checks that end in a terminal, replayable rejection.
  function admit(body, baseUrl) {
    checkEnvelope('job', body);
    const model = resolveModel(body.model);
    if (body.quote_id !== undefined && body.pricing_mode === 'current') {
      throw new ApiError(400, 'invalid_request', 'quote_id cannot be combined with pricing_mode "current".', { details: [{ field: 'quote_id', reason: 'conflicts_with_pricing_mode' }] });
    }
    const pricingMode = body.quote_id !== undefined ? 'quoted' : (body.pricing_mode ?? 'current');
    if (pricingMode === 'quoted' && body.quote_id === undefined) {
      throw new ApiError(400, 'invalid_request', 'pricing_mode "quoted" requires quote_id.', { details: [{ field: 'quote_id', reason: 'required' }] });
    }
    validateInput(model, body);

    let quote = null;
    let price;
    if (pricingMode === 'quoted') {
      quote = state.quotes.get(body.quote_id);
      if (!quote) throw new ApiError(404, 'not_found', 'The requested resource was not found.');
      if (quote.consumed_by_job_id) throw new ApiError(409, 'quote_already_used', 'This quote already authorized a job; inspect the original job.', { jobId: quote.consumed_by_job_id });
      if (projectQuote(quote).status === 'expired') throw new ApiError(410, 'quote_expired', 'The quote has expired; obtain a new quote for a new authorized purchase.');
      if (quote.model !== model.id || quote.input_sha256 !== sha256(canonical(body.input))) {
        throw new ApiError(409, 'quote_mismatch', 'The request does not match the quoted inputs.');
      }
      price = toMicros(quote.quoted_amount);
    } else {
      price = priceFor(model, body.input).amount;
    }

    const ceilings = [body.max_charge_amount, state.account.perRequestSpendLimit].filter((v) => v !== undefined && v !== null).map(toMicros);
    if (ceilings.length === 0 && pricingMode === 'current') {
      throw new ApiError(400, 'spend_limit_required', 'Set max_charge_amount; no standing per-request spend limit applies.', { details: [{ field: 'max_charge_amount', reason: 'required' }] });
    }
    const ceiling = ceilings.length ? Math.min(...ceilings) : price;
    if (price > ceiling) {
      throw new ApiError(402, 'price_limit_exceeded', `The price ${fmt(price)} is above the spending limit ${fmt(ceiling)}.`, { details: [{ field: 'max_charge_amount', reason: 'below_price' }] });
    }
    if (waitingJobs().length >= cfg.maxWaitingJobs && activeCount() >= cfg.maxActiveJobs) {
      throw new ApiError(429, 'queue_full', 'The account waiting limit is reached.', { retryable: true, retryAfterSeconds: cfg.retryAfterSeconds });
    }
    if (available() < price) {
      throw new ApiError(402, 'insufficient_funds', 'The balance is too low for this job. Add money in the console under Billing, then send the job again.', { details: [{ field: 'max_charge_amount', reason: 'insufficient_available_balance' }] });
    }

    const t = now();
    const job = {
      id: rid('job'),
      model,
      mediaType: model.media_type,
      outputCount: priceFor(model, body.input).count,
      input: body.input,
      clientReferenceId: body.client_reference_id ?? null,
      pricingMode,
      quote,
      authorized: pricingMode === 'quoted' && body.max_charge_amount === undefined ? price : ceiling,
      accepted: price,
      status: 'queued',
      version: 1,
      createdAt: t,
      updatedAt: t,
      sent: false,
      waitReason: 'account_capacity',
      waitingExpiresAt: t + cfg.waitingTimeoutSeconds * 1000,
      error: null,
      billing: { reserved: price, charged: 0, released: 0, state: 'reserved' },
      outcome: plannedOutcome(body.input),
    };
    if (activeCount() < cfg.maxActiveJobs) {
      dispatch(job, t);
      job.waitReason = 'provider_capacity';
      job.waitingExpiresAt = null;
    }
    state.jobs.set(job.id, job);
    if (quote) quote.consumed_by_job_id = job.id;
    if (quote) quote.status = 'consumed';
    addLedger(t, { kind: 'reserve', amount: price, dAvail: -price, dRes: price, source: 'api_job', sourceRef: job.id, jobId: job.id });
    return { status: 202, body: projectJob(job, baseUrl) };
  }

  function requireKey(headers) {
    const key = headers['idempotency-key'];
    if (!key) throw new ApiError(400, 'idempotency_key_required', 'An Idempotency-Key header is required.', { details: [{ field: 'Idempotency-Key', reason: 'required' }] });
    if (key.length > 255) throw new ApiError(400, 'invalid_request', 'Idempotency-Key must be at most 255 characters.', { details: [{ field: 'Idempotency-Key', reason: 'too_long' }] });
    return key;
  }

  function submitJob(body, headers, baseUrl) {
    const key = requireKey(headers);
    // The whole request is the caller's intent; key order and whitespace do not matter.
    const intent = canonical(body);
    const receipt = state.receipts.get(key);
    if (receipt) {
      if (receipt.intent !== intent) throw new ApiError(409, 'idempotency_key_conflict', 'This key was already used for a different request.');
      if (receipt.kind === 'accepted' || receipt.kind === 'terminal') return { ...receipt.response, replay: true };
      if (receipt.kind === 'retryable' && now() < receipt.retryAt) {
        const wait = Math.ceil((receipt.retryAt - now()) / 1000);
        throw new ApiError(429, 'queue_full', 'The account waiting limit is reached.', { retryable: true, retryAfterSeconds: wait });
      }
    }

    // Injected faults fire once per key, so a retry with the same key goes through.
    const text = JSON.stringify(body.input ?? {});
    if (text.includes(TOKENS.queueFull) && !state.consumedFaults.has(`${key}:queue_full`)) {
      state.consumedFaults.add(`${key}:queue_full`);
      state.receipts.set(key, { intent, kind: 'retryable', retryAt: now() + cfg.retryAfterSeconds * 1000 });
      throw new ApiError(429, 'queue_full', 'The account waiting limit is reached.', { retryable: true, retryAfterSeconds: cfg.retryAfterSeconds });
    }
    if (text.includes(TOKENS.unavailable) && !state.consumedFaults.has(`${key}:unavailable`)) {
      state.consumedFaults.add(`${key}:unavailable`);
      throw new ApiError(503, 'service_unavailable', 'The service is temporarily unavailable; retry the same request and Idempotency-Key.', { retryable: true, retryAfterSeconds: cfg.retryAfterSeconds });
    }

    try {
      const response = admit(body, baseUrl);
      state.receipts.set(key, { intent, kind: 'accepted', response });
      return response;
    } catch (e) {
      if (e instanceof ApiError && e.status === 429) {
        state.receipts.set(key, { intent, kind: 'retryable', retryAt: now() + (e.retryAfterSeconds ?? cfg.retryAfterSeconds) * 1000 });
      } else if (e instanceof ApiError && e.status < 500) {
        state.receipts.set(key, { intent, kind: 'terminal', response: errorResponse(e) });
      }
      throw e;
    }
  }

  function cancelJob(job, baseUrl) {
    if (job.status === 'succeeded' || job.status === 'failed') {
      throw new ApiError(409, 'job_not_cancelable', 'The job already has a final execution outcome.', { jobId: job.id });
    }
    if (job.status === 'canceled') return { status: 200, body: projectJob(job, baseUrl) };
    if (job.status !== 'cancel_requested') {
      transition(job, now(), { status: 'cancel_requested', waitReason: null, waitingExpiresAt: null });
      job.cancelAt = now() + cfg.stepMs;
    }
    // Guidance copy from CANCEL_MESSAGES (lib/gateway/bridge/operations.ts, #2646).
    const message = job.sent
      ? 'Cancellation requested. The job was already sent, so it will be charged unless it fails.'
      : 'Cancellation requested. The full amount will be refunded unless the job completes first.';
    return { status: 202, body: { ...projectJob(job, baseUrl), message } };
  }

  function page(items, query, max = 100) {
    const limit = query.has('limit') ? Number(query.get('limit')) : 50;
    if (!Number.isInteger(limit) || limit < 1 || limit > max) {
      throw new ApiError(400, 'invalid_request', `limit must be an integer from 1 to ${max}.`, { details: [{ field: 'limit', reason: 'out_of_range' }] });
    }
    const cursor = query.get('cursor');
    let start = 0;
    if (cursor) {
      const after = Buffer.from(cursor, 'base64url').toString();
      const i = items.findIndex((x) => x.id === after);
      if (i < 0) throw new ApiError(400, 'invalid_request', 'cursor is not valid.', { details: [{ field: 'cursor', reason: 'invalid' }] });
      start = i + 1;
    }
    const slice = items.slice(start, start + limit);
    const hasMore = start + limit < items.length;
    return { slice, next_cursor: hasMore ? Buffer.from(slice[slice.length - 1].id).toString('base64url') : null, has_more: hasMore };
  }

  function ledgerPage(query) {
    const after = query.has('after_seq') ? Number(query.get('after_seq')) : 0;
    const through = query.has('through_seq') ? Number(query.get('through_seq')) : state.seq;
    const limit = query.has('limit') ? Number(query.get('limit')) : 50;
    for (const [name, v] of [['after_seq', after], ['through_seq', through], ['limit', limit]]) {
      if (!Number.isInteger(v) || v < 0 || (name === 'limit' && (v < 1 || v > 100))) {
        throw new ApiError(400, 'invalid_request', `${name} is not valid.`, { details: [{ field: name, reason: 'out_of_range' }] });
      }
    }
    const entries = state.ledger.filter((e) => e.sequence > after && e.sequence <= through);
    const data = entries.slice(0, limit);
    return {
      api_version: 'v1',
      object: 'ledger_page',
      account_id: state.account.id,
      data,
      snapshot_seq: through,
      next_after_seq: data.length ? data[data.length - 1].sequence : after,
      has_more: entries.length > data.length,
    };
  }

  function usageReport(query) {
    const DAY = 86_400_000;
    const day = (ms) => iso(ms).slice(0, 10);
    const bad = (field, reason) => new ApiError(400, 'invalid_request', 'The request is invalid.', { details: [{ field, reason }] });
    for (const name of query.keys()) {
      if (name !== 'start' && name !== 'end') throw bad(name, 'unsupported_parameter');
      if (query.getAll(name).length > 1) throw bad(name, 'repeated_parameter');
    }
    const read = (name, fallback) => {
      const raw = query.get(name);
      if (raw === null) return fallback;
      const ms = /^\d{4}-\d{2}-\d{2}$/.test(raw) ? Date.parse(`${raw}T00:00:00Z`) : NaN;
      if (Number.isNaN(ms) || day(ms) !== raw) throw bad(name, 'invalid');
      return ms;
    };
    const tomorrow = Date.parse(`${day(now())}T00:00:00Z`) + DAY;
    const end = read('end', tomorrow);
    const start = read('start', end - 30 * DAY);
    if (start >= end || start >= tomorrow) throw bad('start', 'out_of_range');
    if (end - start > 92 * DAY) throw bad('end', 'out_of_range');
    const rows = new Map();
    for (const entry of state.ledger) {
      const at = Date.parse(entry.created_at);
      if (entry.kind !== 'capture' || at < start || at >= end) continue;
      const date = day(at);
      const model = state.jobs.get(entry.job_id).model.id;
      const row = rows.get(`${date} ${model}`) ?? { date, model, jobs: 0, spend: 0 };
      rows.set(`${date} ${model}`, { ...row, jobs: row.jobs + 1, spend: row.spend + toMicros(entry.amount) });
    }
    const data = [...rows.entries()].sort(([a], [b]) => (a < b ? -1 : 1)).map(([, row]) => row);
    return {
      api_version: 'v1',
      object: 'usage_report',
      account_id: state.account.id,
      start: day(start),
      end: day(end),
      currency: 'USD',
      snapshot_seq: state.seq,
      total_spend: fmt(data.reduce((sum, row) => sum + row.spend, 0)),
      total_jobs: data.reduce((sum, row) => sum + row.jobs, 0),
      data: data.map(({ date, model, jobs, spend }) => ({
        date,
        model,
        api_key_id: 'key_mock_1',
        api_key_name: 'mock',
        api_key_last_four: cfg.apiKey.slice(-4),
        api_key_revoked: false,
        jobs,
        spend: fmt(spend),
      })),
    };
  }

  function balance() {
    const a = available();
    const r = reserved();
    return {
      api_version: 'v1',
      object: 'balance',
      account_id: state.account.id,
      currency: 'USD',
      available_amount: fmt(a),
      reserved_amount: fmt(r),
      total_usable_amount: fmt(a + r),
      frozen_amount: '0.000000',
      debt_amount: '0.000000',
      funding_breakdown: [
        { source: 'paid_principal', available_amount: fmt(a), reserved_amount: fmt(r) },
        { source: 'bonus', available_amount: '0.000000', reserved_amount: '0.000000' },
        { source: 'reward', available_amount: '0.000000', reserved_amount: '0.000000' },
      ],
      ledger_sequence: state.seq,
      as_of: iso(now()),
    };
  }

  function account() {
    return {
      api_version: 'v1',
      object: 'api_account',
      id: state.account.id,
      status: state.account.status,
      limits: {
        max_active_jobs: cfg.maxActiveJobs,
        max_waiting_jobs: cfg.maxWaitingJobs,
        submissions_per_minute: 60,
        as_of: iso(state.bootAt),
        per_request_spend_limit: state.account.perRequestSpendLimit,
        waiting_timeout_seconds: cfg.waitingTimeoutSeconds,
      },
      created_at: iso(state.bootAt),
    };
  }

  function createFile(body, headers, baseUrl) {
    const key = requireKey(headers);
    const intent = canonical(body);
    const prior = state.fileReceipts.get(key);
    if (prior) {
      if (prior.intent !== intent) throw new ApiError(409, 'idempotency_key_conflict', 'This key was already used for a different request.');
      return { ...prior.response, replay: true };
    }
    checkEnvelope('file', body);
    const id = rid('file');
    const uploadExpiresAt = now() + 3600 * 1000;
    state.files.set(id, { id, status: 'awaiting_upload', mimeType: body.mime_type, sizeBytes: body.size_bytes, uploadExpiresAt, uploadedAt: null });
    const response = {
      status: 201,
      body: {
        api_version: 'v1',
        object: 'input_file_upload',
        file_id: id,
        status: 'awaiting_upload',
        upload: {
          method: 'PUT',
          url: `${baseUrl}/mock-uploads/${id}`,
          headers: { 'Content-Type': body.mime_type, 'If-None-Match': '*' },
          expires_at: iso(uploadExpiresAt),
        },
        retention_days_after_upload: 7,
        provider_fetch_url_ttl_seconds: 86400,
      },
    };
    state.fileReceipts.set(key, { intent, response });
    return response;
  }

  // Behaves like a presigned object-storage PUT: the signed headers must be sent as
  // returned, the URL expires, the object is write-once and must match size_bytes.
  function storagePut(file, headers, body) {
    const text = (status, message) => ({ status, raw: Buffer.from(message), contentType: 'text/plain' });
    if (now() > file.uploadExpiresAt) return text(403, 'Upload URL expired; allocate a new upload.');
    if (headers['content-type'] !== file.mimeType || headers['if-none-match'] !== '*') {
      return text(403, `Send the headers returned by POST /v1/files: Content-Type: ${file.mimeType} and If-None-Match: *.`);
    }
    if (file.status === 'uploaded') return text(412, 'The object already exists; uploads are write-once.');
    const size = body ? Buffer.byteLength(body) : 0;
    if (size !== file.sizeBytes) return text(400, `Expected ${file.sizeBytes} bytes, got ${size}.`);
    file.status = 'uploaded';
    file.uploadedAt = now();
    return text(200, '');
  }

  // ----- dispatcher -----

  function route(req, baseUrl) {
    const url = new URL(req.url, 'http://mock.local');
    const path = url.pathname.replace(/\/+$/, '') || '/';
    const { method } = req;
    const headers = Object.fromEntries(Object.entries(req.headers ?? {}).map(([k, v]) => [k.toLowerCase(), v]));

    // Local helpers, no auth.
    if (path.startsWith('/mock-assets/')) {
      const ext = path.endsWith('.mp4') ? 'mp4' : 'png';
      return { status: 200, raw: ASSETS[ext].bytes, contentType: ASSETS[ext].type };
    }
    const upload = path.match(/^\/mock-uploads\/([\w-]+)$/);
    if (upload && method === 'PUT') {
      const file = state.files.get(upload[1]);
      if (!file) throw new ApiError(404, 'not_found', 'The requested resource was not found.');
      return storagePut(file, headers, req.body);
    }
    if (path === '/__mock/reset' && method === 'POST') {
      reset(parseBody(req));
      return { status: 200, body: { ok: true, balance: balance() } };
    }
    if (path === '/__mock/state' && method === 'GET') {
      tick();
      return { status: 200, body: { balance: balance(), jobs: [...state.jobs.values()].map((j) => projectJob(j, baseUrl)) } };
    }

    if (!path.startsWith('/v1/') && path !== '/v1') throw new ApiError(404, 'not_found', 'The requested resource was not found.');
    const auth = headers.authorization ?? '';
    if (auth !== `Bearer ${cfg.apiKey}`) throw new ApiError(401, 'unauthorized', 'A valid API credential is required.');
    tick();

    if (method === 'GET' && path === '/v1/models') {
      // Contract: unpaged, at most 200 entries, disabled models listed with enabled: false.
      return { status: 200, body: { api_version: 'v1', object: 'list', data: models.slice(0, 200).map(publicModel) }, withRequestId: true };
    }
    if (method === 'GET' && path === '/v1/capabilities') {
      // Contract: `model` is the exact catalog ID, read once from the parsed query
      // (no extra decoding), with no slug or profile_slug fallback.
      const ids = url.searchParams.getAll('model');
      const invalid = (reason) =>
        new ApiError(400, 'invalid_request', 'The request is invalid.', { details: [{ field: 'model', reason }] });
      if (ids.length > 1) throw invalid('repeated');
      if (ids.length === 0 || ids[0] === '') throw invalid('required');
      const model = modelById.get(ids[0]);
      if (!model) throw new ApiError(404, 'not_found', 'The requested resource was not found.');
      return { status: 200, body: { api_version: 'v1', object: 'model_capabilities', model: capabilitiesModel(model) } };
    }
    if (method === 'GET' && path === '/v1/account') return { status: 200, body: account() };
    if (method === 'GET' && path === '/v1/balance') return { status: 200, body: balance() };
    if (method === 'GET' && path === '/v1/ledger') return { status: 200, body: ledgerPage(url.searchParams) };
    if (method === 'GET' && path === '/v1/usage') return { status: 200, body: usageReport(url.searchParams), withRequestId: true };
    if (method === 'POST' && path === '/v1/files') return createFile(parseBody(req), headers, baseUrl);
    if (method === 'POST' && path === '/v1/quotes') return createQuote(parseBody(req));
    const quoteMatch = path.match(/^\/v1\/quotes\/([\w-]+)$/);
    if (method === 'GET' && quoteMatch) {
      const quote = state.quotes.get(quoteMatch[1]);
      if (!quote) throw new ApiError(404, 'not_found', 'The requested resource was not found.');
      return { status: 200, body: projectQuote(quote) };
    }
    if (method === 'POST' && path === '/v1/jobs') return submitJob(parseBody(req), headers, baseUrl);
    if (method === 'GET' && path === '/v1/jobs') {
      const all = [...state.jobs.values()].sort((a, b) => b.createdAt - a.createdAt || (a.id < b.id ? 1 : -1));
      const { slice, next_cursor, has_more } = page(all, url.searchParams);
      return { status: 200, body: { api_version: 'v1', object: 'list', data: slice.map((j) => projectJob(j, baseUrl)), next_cursor, has_more } };
    }
    const jobMatch = path.match(/^\/v1\/jobs\/([\w-]+)(\/cancel)?$/);
    if (jobMatch) {
      const job = state.jobs.get(jobMatch[1]);
      if (!job) throw new ApiError(404, 'not_found', 'The requested resource was not found.');
      if (method === 'GET' && !jobMatch[2]) return { status: 200, body: projectJob(job, baseUrl) };
      if (method === 'POST' && jobMatch[2]) return cancelJob(job, baseUrl);
    }
    throw new ApiError(404, 'not_found', 'The requested resource was not found.');
  }

  function parseBody(req) {
    if (req.body === undefined || req.body === null || req.body === '') return {};
    const text = typeof req.body === 'string' ? req.body : Buffer.from(req.body).toString('utf8');
    try {
      const parsed = JSON.parse(text);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('not an object');
      return parsed;
    } catch {
      throw new ApiError(400, 'invalid_request', 'The request body must be a JSON object.');
    }
  }

  function errorResponse(e) {
    const body = {
      api_version: 'v1',
      error: { code: e.code, message: e.message, retryable: e.retryable, details: e.details },
      request_id: null,
    };
    if (e.retryAfterSeconds !== undefined) body.error.retry_after_seconds = e.retryAfterSeconds;
    if (e.jobId) body.job_id = e.jobId;
    return { status: e.status, body, retryAfterSeconds: e.retryAfterSeconds, isError: true };
  }

  /**
   * @param {{method: string, url: string, headers?: Record<string,string>, body?: string|Buffer}} req
   * @param {{baseUrl?: string}} [ctx]
   * @returns {{status: number, headers: Record<string,string>, body: Buffer}}
   */
  function handle(req, ctx = {}) {
    const requestId = rid('req');
    const baseUrl = cfg.publicUrl ?? ctx.baseUrl ?? 'http://localhost:4010';
    const headers = { 'X-Request-Id': requestId, 'Cache-Control': 'private, no-store' };
    let result;
    try {
      result = route(req, baseUrl);
    } catch (e) {
      if (!(e instanceof ApiError)) {
        console.error(e);
        e = new ApiError(500, 'internal_error', 'Unexpected mock error.');
      }
      result = errorResponse(e);
    }
    if (result.raw) {
      return { status: result.status, headers: { ...headers, 'Content-Type': result.contentType }, body: result.raw };
    }
    // Contract: errors, single-job bodies (JobResponse/JobCancelAccepted), the model list and the usage report carry request_id.
    const withId = result.isError || result.withRequestId || result.body?.object === 'job';
    const body = withId ? { ...result.body, request_id: requestId } : result.body;
    if (result.retryAfterSeconds !== undefined) headers['Retry-After'] = String(result.retryAfterSeconds);
    if (result.replay) headers['X-Idempotent-Replay'] = 'true';
    headers['Content-Type'] = 'application/json';
    return { status: result.status, headers, body: Buffer.from(JSON.stringify(body)) };
  }

  reset();
  return { handle, reset, config: cfg };
}

#!/usr/bin/env node
// In-memory stand-in for the /v1 business API, built from the contract examples in
// docs/api-platform/, so the SDK e2e suites can make real HTTP calls today. Zero dependencies.
//
// NOT the mock server in packages/api-mock. It follows the same
// spec as that mock (endpoints, prompt tokens, error shapes) so the e2e suites can
// be pointed at that mock unchanged: set ASTORIE_E2E_BASE_URL.
//
//   node packages/sdk-fixtures/stub-server.mjs [--port 4010]    prints "listening on http://127.0.0.1:<port>"
//   STUB_STARTING_BALANCE=5.000000 (default)
//
// Prompt tokens: __fail__ -> failed (generation_failed); __bad__ -> failed (invalid_input,
// non-retryable); __timeout__ -> stays running until cancelled; __queue_full__ -> 429 queue_full,
// Retry-After 2; __unavailable__ -> 503 service_unavailable. A missing prompt is a submit-time 400.
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";

const examples = new Map(
  JSON.parse(
    readFileSync(new URL("../../docs/api-platform/API_V0_1_EXAMPLES.json", import.meta.url), "utf8"),
  ).cases.map((c) => [
    c.id,
    c.response.example.value,
  ]),
);
const template = (id) => structuredClone(examples.get(id));

// GET /v1/models serves the contract's public CatalogModel entries as they are. Quoting and
// charging also need each model's SKU, price version and media type, which the public catalog
// no longer carries; keep them here, as packages/api-mock does. demo/video-v1 is listed with
// enabled: false but stays submittable, like in that mock, so the video flow stays testable.
const COMMERCIAL = {
  "demo/image-v1": { sku_id: "sku_demo_image_1", media_type: "image", amount: "0.100000", price_version: "price_demo_image_1" },
  "demo/video-v1": { sku_id: "sku_demo_video_1", media_type: "video", amount: "0.500000", price_version: "price_demo_video_1" },
};
const MODELS = template("model_catalog_synthetic").data.map((m) => {
  const c = COMMERCIAL[m.id];
  return {
    ...m,
    sku_id: c.sku_id,
    media_type: c.media_type,
    status: m.enabled ? "available" : "paused",
    output_count: 1,
    pricing: { currency: "USD", unit: "output", amount: c.amount, price_version: c.price_version },
    policy_version: "policy_demo_d0105_1",
  };
});
// GET /v1/capabilities `model`: the contract's closed Model fields only.
const capabilityModel = (m) => ({
  id: m.id,
  model_revision: m.model_revision,
  sku_id: m.sku_id,
  media_type: m.media_type,
  status: m.status,
  input_schema: m.input_schema,
  output_count: m.output_count,
  pricing: m.pricing,
  policy_version: m.policy_version,
});
const DURATION_MS = { "demo/image-v1": 300, "demo/video-v1": 1500 };
const QUEUED_MS = 80;
const QUOTE_TTL_MS = 5 * 60_000;

// Money is integer micro-USD internally and six-decimal strings on the wire.
const micros = (s) => {
  const [whole, frac = ""] = s.split(".");
  return Number(whole) * 1_000_000 + Number(frac.padEnd(6, "0").slice(0, 6));
};
const usd = (m) => `${Math.floor(m / 1_000_000)}.${String(m % 1_000_000).padStart(6, "0")}`;
const MONEY = /^(0|[1-9][0-9]*)\.[0-9]{6}$/;

const wallet = { available: micros(process.env.STUB_STARTING_BALANCE ?? "5.000000"), reserved: 0 };
const jobs = new Map();
const quotes = new Map();
const receipts = new Map(); // Idempotency-Key -> { intent, jobId }
const now = () => new Date().toISOString();
const shortId = (prefix) => `${prefix}_${randomUUID().replaceAll("-", "").slice(0, 16)}`;

function send(res, status, body, extraHeaders = {}) {
  const requestId = body?.request_id ?? shortId("req");
  // Contract (JobResponse / JobCancelAccepted): single-job bodies repeat X-Request-Id.
  if (body?.object === "job") body.request_id = requestId;
  res.writeHead(status, {
    "content-type": "application/json",
    "cache-control": "private, no-store",
    "x-request-id": requestId,
    ...extraHeaders,
  });
  res.end(JSON.stringify(body));
}

function fail(res, status, code, message, { retryable = false, retryAfter, jobId } = {}) {
  const error = { code, message, retryable, details: [] };
  const headers = {};
  if (retryAfter !== undefined) {
    error.retry_after_seconds = retryAfter;
    headers["retry-after"] = String(retryAfter);
  }
  const body = { api_version: "v1", error, request_id: shortId("req") };
  if (jobId) body.job_id = jobId;
  send(res, status, body, headers);
}

// -- job lifecycle -----------------------------------------------------------------------------

function outcome(job) {
  const prompt = String(job.input?.prompt ?? "");
  if (prompt.includes("__fail__")) {
    return { status: "failed", error: { code: "generation_failed", message: "Mock generation failed.", retryable: true, details: [] } };
  }
  if (prompt.includes("__bad__")) {
    return { status: "failed", error: { code: "invalid_input", message: "Mock provider rejected the input.", retryable: false, details: [] } };
  }
  const type = job.model === "demo/video-v1" ? "video" : "image";
  const ext = type === "video" ? "mp4" : "png";
  return {
    status: "succeeded",
    output: {
      availability: "available",
      assets: [{ id: shortId("file"), type, mime_type: `${type}/${ext}`, url: `https://files.example.invalid/${job.id}/0.${ext}` }],
    },
  };
}

/** Moves money exactly once when a job reaches a final state. */
function settle(job, chargedMicros) {
  const released = job.price - chargedMicros;
  wallet.reserved -= job.price;
  wallet.available += released;
  job.billing = {
    ...job.billing,
    reserved_amount: "0.000000",
    charged_amount: usd(chargedMicros),
    released_amount: usd(released),
    state: chargedMicros > 0 ? "settled" : "released",
  };
}

function finalize(job, status, fields = {}) {
  job.status = status;
  job.version += 1;
  Object.assign(job, fields);
  settle(job, status === "succeeded" ? job.price : status === "canceled" ? (job.dispatched ? job.price : 0) : 0);
  job.final = true;
}

/** Advances a job lazily on read, so polling sees queued -> running -> terminal. */
function advance(job) {
  if (job.final) return job;
  if (job.status === "cancel_requested") {
    finalize(job, "canceled");
    return job;
  }
  const elapsed = Date.now() - job.startedAt;
  if (job.status === "queued" && elapsed >= QUEUED_MS) {
    job.status = "running";
    job.wait_reason = null;
    job.dispatched = true; // cancellation after dispatch is charged in full
    job.version += 1;
  }
  const hangs = String(job.input?.prompt ?? "").includes("__timeout__");
  if (job.status === "running" && !hangs && elapsed >= DURATION_MS[job.model]) {
    const { status, ...fields } = outcome(job);
    finalize(job, status, fields);
  }
  return job;
}

function view(job) {
  const { input, price, startedAt, dispatched, final, ...wire } = job;
  return { ...wire, updated_at: now() };
}

// -- routes ------------------------------------------------------------------------------------

function balance() {
  const body = template("balance_funded");
  return {
    ...body,
    available_amount: usd(wallet.available),
    reserved_amount: usd(wallet.reserved),
    total_usable_amount: usd(wallet.available + wallet.reserved),
    funding_breakdown: body.funding_breakdown.map((row) =>
      row.source === "paid_principal"
        ? { ...row, available_amount: usd(wallet.available), reserved_amount: usd(wallet.reserved) }
        : row,
    ),
    as_of: now(),
  };
}

function validInput(res, body) {
  const model = MODELS.find((m) => m.id === body.model);
  if (!model) {
    fail(res, 403, "model_not_available", `Model ${body.model} is not available to this account.`);
    return null;
  }
  if (typeof body.input?.prompt !== "string" || body.input.prompt.length === 0) {
    fail(res, 400, "invalid_input", "input.prompt is required.");
    return null;
  }
  return model;
}

function createQuote(res, body) {
  const model = validInput(res, body);
  if (!model) return;
  const quote = {
    ...template("quote_image"),
    id: shortId("quo"),
    model: model.id,
    model_revision: model.model_revision,
    sku_id: model.sku_id,
    list_amount: model.pricing.amount,
    discount_percent: 0,
    quoted_amount: model.pricing.amount,
    max_charge_amount: model.pricing.amount,
    price_version: model.pricing.price_version,
    created_at: now(),
    expires_at: new Date(Date.now() + QUOTE_TTL_MS).toISOString(),
    consumed_by_job_id: null,
  };
  quotes.set(quote.id, { quote, input: JSON.stringify(body.input) });
  send(res, 201, quote);
}

function submitJob(req, res, body) {
  const key = req.headers["idempotency-key"];
  if (!key) return fail(res, 400, "idempotency_key_required", "An Idempotency-Key header is required.");
  const intent = JSON.stringify(sortKeys(body));
  const receipt = receipts.get(key);
  if (receipt) {
    if (receipt.intent !== intent) {
      return fail(res, 409, "idempotency_key_conflict", "This key was already used for a different request.");
    }
    return send(res, 202, view(advance(jobs.get(receipt.jobId))), { "x-idempotent-replay": "true" });
  }

  const prompt = String(body.input?.prompt ?? "");
  if (prompt.includes("__queue_full__")) {
    return fail(res, 429, "queue_full", "The account waiting limit is reached.", { retryable: true, retryAfter: 2 });
  }
  if (prompt.includes("__unavailable__")) {
    return fail(res, 503, "service_unavailable", "Service temporarily unavailable.", { retryable: true, retryAfter: 1 });
  }
  const model = validInput(res, body);
  if (!model) return;

  let price = micros(model.pricing.amount);
  let quoteId = null;
  if (body.quote_id) {
    const stored = quotes.get(body.quote_id);
    if (!stored) return fail(res, 404, "not_found", "Quote not found.");
    if (Date.parse(stored.quote.expires_at) < Date.now()) return fail(res, 410, "quote_expired", "The quote has expired.");
    if (stored.quote.consumed_by_job_id) return fail(res, 409, "quote_already_used", "The quote was already used.");
    if (stored.input !== JSON.stringify(body.input)) return fail(res, 409, "quote_mismatch", "Input differs from the quote.");
    price = micros(stored.quote.quoted_amount);
    quoteId = body.quote_id;
  } else {
    if (body.max_charge_amount === undefined) {
      return fail(res, 400, "spend_limit_required", "A finite spending ceiling is required.");
    }
    if (!MONEY.test(body.max_charge_amount)) return fail(res, 400, "invalid_request", "max_charge_amount must be a six-decimal string.");
    if (micros(body.max_charge_amount) < price) {
      return fail(res, 402, "price_limit_exceeded", "The current price exceeds max_charge_amount.");
    }
  }
  if (wallet.available < price) {
    return fail(res, 402, "insufficient_funds", "The balance is too low for this job. Add money in the console under Billing, then send the job again.");
  }

  wallet.available -= price;
  wallet.reserved += price;
  const id = shortId("job");
  const job = {
    ...template("job_current_price_accepted"),
    id,
    model: model.id,
    model_revision: model.model_revision,
    sku_id: model.sku_id,
    status: "queued",
    version: 1,
    client_reference_id: body.client_reference_id ?? null,
    wait_reason: "account_capacity",
    output: { availability: "not_ready", assets: [] },
    error: null,
    billing: {
      currency: "USD",
      quote_id: quoteId,
      list_amount: usd(price),
      discount_percent: 0,
      quoted_amount: quoteId ? usd(price) : null,
      pricing_mode: quoteId ? "quoted" : "current",
      accepted_max_charge_amount: usd(price),
      reserved_amount: usd(price),
      charged_amount: "0.000000",
      released_amount: "0.000000",
      reversed_amount: "0.000000",
      state: "reserved",
    },
    created_at: now(),
    links: { self: `/v1/jobs/${id}`, cancel: `/v1/jobs/${id}/cancel` },
    waiting_expires_at: new Date(Date.now() + 15 * 60_000).toISOString(),
    input: body.input,
    price,
    startedAt: Date.now(),
    dispatched: false,
    final: false,
  };
  jobs.set(id, job);
  receipts.set(key, { intent, jobId: id });
  if (quoteId) quotes.get(quoteId).quote.consumed_by_job_id = id;
  send(res, 202, view(job));
}

function cancelJob(res, job) {
  advance(job);
  if (job.status === "canceled") return send(res, 200, view(job));
  if (job.final) return fail(res, 409, "job_not_cancelable", "The job already has a final execution outcome.", { jobId: job.id });
  if (job.status !== "cancel_requested") {
    job.status = "cancel_requested";
    job.version += 1;
  }
  send(res, 202, view(job));
}

function sortKeys(value) {
  if (Array.isArray(value)) return value.map(sortKeys);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.keys(value).sort().map((k) => [k, sortKeys(value[k])]));
  }
  return value;
}

async function readJson(req) {
  let raw = "";
  for await (const chunk of req) raw += chunk;
  return raw ? JSON.parse(raw) : {};
}

const server = createServer(async (req, res) => {
  const url = new URL(req.url, "http://stub");
  const path = url.pathname;
  const auth = req.headers.authorization ?? "";
  if (!/^Bearer \S+$/.test(auth)) return fail(res, 401, "unauthorized", "A valid API credential is required.");

  let body = {};
  if (req.method === "POST") {
    try {
      body = await readJson(req);
    } catch {
      return fail(res, 400, "invalid_request", "The body is not valid JSON.");
    }
  }

  if (req.method === "GET" && path === "/v1/models") return send(res, 200, template("model_catalog_synthetic"));
  if (req.method === "GET" && path === "/v1/capabilities") {
    const ids = url.searchParams.getAll("model");
    if (ids.length > 1) return fail(res, 400, "invalid_request", "The model query parameter is repeated.");
    const id = ids[0];
    if (!id) return fail(res, 400, "invalid_request", "The model query parameter is required.");
    const model = MODELS.find((m) => m.id === id);
    if (!model) return fail(res, 404, "not_found", "The requested resource was not found.");
    return send(res, 200, { api_version: "v1", object: "model_capabilities", model: capabilityModel(model) });
  }
  let match;
  if (req.method === "GET" && path === "/v1/account") return send(res, 200, template("account_enabled"));
  if (req.method === "GET" && path === "/v1/balance") return send(res, 200, balance());
  if (req.method === "GET" && path === "/v1/ledger") return send(res, 200, template("ledger_funding_and_reservation"));
  if (req.method === "GET" && path === "/v1/usage") return send(res, 200, template("usage_two_days"));
  if (req.method === "POST" && path === "/v1/quotes") return createQuote(res, body);
  match = path.match(/^\/v1\/quotes\/([^/]+)$/);
  if (req.method === "GET" && match) {
    const stored = quotes.get(decodeURIComponent(match[1]));
    return stored ? send(res, 200, stored.quote) : fail(res, 404, "not_found", "Quote not found.");
  }
  if (req.method === "POST" && path === "/v1/jobs") return submitJob(req, res, body);
  if (req.method === "GET" && path === "/v1/jobs") {
    const limit = Math.min(Math.max(Number(url.searchParams.get("limit") ?? 50), 1), 100);
    const start = Number(url.searchParams.get("cursor") ?? 0);
    const all = [...jobs.values()].reverse();
    const page = all.slice(start, start + limit).map((j) => view(advance(j)));
    const more = start + limit < all.length;
    return send(res, 200, { api_version: "v1", object: "list", data: page, next_cursor: more ? String(start + limit) : null, has_more: more });
  }
  match = path.match(/^\/v1\/jobs\/([^/]+)(\/cancel)?$/);
  if (match) {
    const job = jobs.get(decodeURIComponent(match[1]));
    if (!job) return fail(res, 404, "not_found", "Job not found.");
    if (req.method === "GET" && !match[2]) return send(res, 200, view(advance(job)));
    if (req.method === "POST" && match[2]) return cancelJob(res, job);
  }
  return fail(res, 404, "not_found", `No route ${req.method} ${path}.`);
});

const portArg = process.argv.indexOf("--port");
const port = portArg === -1 ? 4010 : Number(process.argv[portArg + 1]);
server.listen(port, "127.0.0.1", () => {
  console.log(`listening on http://127.0.0.1:${server.address().port}`);
});

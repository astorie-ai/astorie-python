#!/usr/bin/env node
// HTTP entry point for the /v1 mock. Configuration comes from environment variables;
// see ../README.md.
import { createServer } from 'node:http';
import { createMock } from './mock.mjs';

const env = process.env;
const num = (v) => (v === undefined || v === '' ? undefined : Number(v));
const limit = env.MOCK_PER_REQUEST_SPEND_LIMIT === 'none' ? null : env.MOCK_PER_REQUEST_SPEND_LIMIT;

const port = num(env.PORT) ?? 4010;
const mock = createMock({
  apiKey: env.MOCK_API_KEY,
  balance: env.MOCK_BALANCE,
  perRequestSpendLimit: limit,
  stepMs: num(env.MOCK_STEP_MS),
  retryAfterSeconds: num(env.MOCK_RETRY_AFTER_SECONDS),
  quoteTtlSeconds: num(env.MOCK_QUOTE_TTL_SECONDS),
  waitingTimeoutSeconds: num(env.MOCK_WAITING_TIMEOUT_SECONDS),
  maxActiveJobs: num(env.MOCK_MAX_ACTIVE_JOBS),
  maxWaitingJobs: num(env.MOCK_MAX_WAITING_JOBS),
  publicUrl: env.MOCK_PUBLIC_URL,
});

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, PUT, OPTIONS',
  'Access-Control-Allow-Headers': 'Authorization, Content-Type, Idempotency-Key, If-None-Match',
  'Access-Control-Expose-Headers': 'X-Request-Id, Retry-After, X-Idempotent-Replay',
};

const server = createServer((req, res) => {
  if (req.method === 'OPTIONS') {
    res.writeHead(204, CORS).end();
    return;
  }
  const chunks = [];
  req.on('data', (c) => chunks.push(c));
  req.on('end', () => {
    const out = mock.handle(
      { method: req.method, url: req.url, headers: req.headers, body: Buffer.concat(chunks) },
      { baseUrl: `http://${req.headers.host ?? `localhost:${port}`}` },
    );
    res.writeHead(out.status, { ...CORS, ...out.headers }).end(out.body);
    if (env.MOCK_QUIET !== '1') console.log(`${req.method} ${req.url} -> ${out.status}`);
  });
});

server.listen(port, () => {
  const c = mock.config;
  console.log(`/v1 mock listening on http://localhost:${port}`);
  console.log(`  API key:         ${c.apiKey}  (Authorization: Bearer ${c.apiKey})`);
  console.log(`  Balance:         ${c.balance} USD; per-request limit: ${c.perRequestSpendLimit ?? 'none'}`);
  console.log(`  Job step:        ${c.stepMs} ms (queued -> running -> done in ~${(3 * c.stepMs) / 1000}s)`);
});

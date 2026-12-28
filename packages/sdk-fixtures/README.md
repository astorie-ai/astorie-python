# Shared SDK fixtures

One directory both client packages read (`packages/sdk-js`, `packages/sdk-python`). Nothing
here is published.

| Path | What |
|---|---|
| `cases.json` | Client behaviour table: retry, idempotency, error typing, wait, cancel, run. Both packages run every case (Python: sync and async). |
| `stub-server.mjs` | In-memory `/v1` for the e2e suites. Not the api-mock server; follows its spec. |

## The contract

Response bodies, statuses and headers come from the API contract itself,
`docs/api-platform/API_V0_1_EXAMPLES.json` (by example id), and the contract checks read
`docs/api-platform/API_V0_1_OPENAPI.json`. Nothing is copied, so a contract change lands in the
same tree as the SDKs and the shared cases fail on it in that PR. After changing the contract,
run `pnpm --filter @astorie/client test` and the Python tests (`packages/sdk-python/README.md`);
failing cases point at what changed.

## `cases.json`

Each case makes one SDK call against a scripted transport:

```jsonc
{
  "id": "unique_snake_case",
  "covers": "which requirement this proves",
  "client": { "max_retries": 3 },              // optional; runners use zero backoff
  "call": { "op": "submit", "model": "...", "input": {}, "max_charge_amount": "0.500000" },
  // op: list_models | get_model | quote | get_quote | submit | get_job | list_jobs | cancel |
  //     wait | run | get_account | get_balance | list_ledger | get_usage  (args use the wire's snake_case)
  "responses": [                                // one per HTTP request, in order
    { "example": "error_queue_full" },          // status, headers and body of a contract example
    { "example": "job_running", "status": 200, "headers": {}, "patch": { "version": 3 } },
    { "status": 400, "body": { } },             // literal response
    { "status": 502, "raw_body": "<html>" },
    { "network_error": true }
  ],
  "repeat_last": false,                         // keep serving the last response
  "expect": {
    "requests": ["POST /v1/jobs"],              // exact METHOD + raw path sequence
    "only_requests": [], "first_request": "", "post_count": 1,
    "query": {},                                // first request's query string
    "same_idempotency_key": true, "idempotency_key_equals": "", "no_idempotency_key": true,
    "request_body": {}, "request_body_omits": [],
    "sleeps_ms_include": [15000],               // delays the client asked for (not really waited)
    "result": {},                               // subset match; submit/run → {job, idempotency_key}
    "result_returns_sent_idempotency_key": true,
    "error": { "type": "ServerError", "base_types": [], "status": 503, "code": "", "retryable": true,
               "request_id": "", "job_id": "", "last_status": "", "carries_idempotency_key": true }
  }
}
```

Runners also assert every request carries the `Authorization` header. Subset match: every
expected key must match; arrays match element-wise on the expected prefix.

## Stub server

```bash
node packages/sdk-fixtures/stub-server.mjs --port 4010     # STUB_STARTING_BALANCE=5.000000
```

Models `demo/image-v1` ($0.10, ~0.3 s) and `demo/video-v1` ($0.50, ~1.5 s) from the contract
catalog example. Prompt tokens as in the api-mock spec: `__fail__`, `__bad__`, `__timeout__`,
`__queue_full__` (429, Retry-After 2), `__unavailable__` (503); a missing prompt is a 400.
Admission pre-debits, success settles, failure and pre-dispatch cancel release, post-dispatch
cancel charges in full (DRAFT §5).

To run the e2e suites against the api-mock server (`packages/api-mock`) instead, start it with no
standing spend limit (the `spend_limit_required` check needs one absent) and point the suites at it:

```bash
MOCK_PER_REQUEST_SPEND_LIMIT=none MOCK_BALANCE=100.000000 pnpm mock:api
export ASTORIE_E2E_BASE_URL=http://127.0.0.1:4010 ASTORIE_E2E_API_KEY=sk_test_mock
pnpm --filter @astorie/client exec vitest run test/e2e.test.ts
pnpm --filter @astorie/client exec vitest run test/acceptance.test.ts
```

and the Python tests with the same two variables (`tests/test_e2e.py`, then
`tests/test_acceptance.py`). Run the acceptance suite on its own: it fills the account's
active-job slots to test a queued cancel, so running it alongside another suite against the
same mock makes that check flaky. It covers the launch acceptance flows on these models: `google/nano-banana-2` image, `bytedance/seedance-2.0-fast`
video with an uploaded input, downloads, the three cancel timings, and resuming by job ID from
a second client. The local stub has no launch models, so these tests skip without the mock.

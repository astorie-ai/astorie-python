# Changelog

## 0.9.1 — 2026-12-28

- The source repository is now https://github.com/astorie-ai/astorie-python.
- `get_usage(start=, end=)`: charged spend per UTC day, model and API key (`GET /v1/usage`).
  `UsageReport` and `UsageRow` types.
- `ModelProvider` type and the optional `providers` list on `Model` and `CatalogModel`.
- `Quote` and `JobBilling` carry `list_amount` and `discount_percent`: the price before the
  account's discount, and the discount itself.
- `Balance.ledger_sequence` is typed as `str`, which is what the API sends.

## 0.9.0 — 2026-12-16

First public release, against the API v0.1 draft contract (revision `0.1.6-draft`).
Base URL is required: pass `base_url=` or set `ASTORIE_BASE_URL` (today
`https://astorie.ai/api/gateway`). There is no default until the public `/v1` host serves.
Published from GitHub Actions with PyPI trusted publishing.

- Sync `Astorie` and async `AsyncAstorie` clients covering models, quotes, jobs (submit, get,
  list, cancel, wait, run), account, balance and ledger.
- Idempotent submit: generated or caller-supplied `Idempotency-Key`, reused across retries,
  returned in `Submission` and carried on every error; `Submission.replayed` reports a server
  replay.
- Bounded retries driven by the server's `error.retryable` flag and `Retry-After`.
- `timeout` bounds every API call, also with a caller-supplied `http_client`; it overrides that client's own timeout for API calls.
- `upload_file()` / `create_file()` for input files (`POST /v1/files`, then a presigned PUT
  that never carries the API key); write-once aware recovery with the same key; `UploadError`.
- `download_asset()` fetches a result asset's bytes (optionally to a path) without sending the
  API key; `DownloadError`.
- Typed errors per HTTP status, plus `InsufficientFundsError`, `IdempotencyKeyConflictError`
  and `JobNotCancelableError`.
- `verify_webhook()` verifies signed job webhooks (Standard Webhooks, stdlib HMAC-SHA256,
  secret rotation, timestamp tolerance) and returns a `WebhookEvent`; `WebhookVerificationError`.

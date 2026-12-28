# astorie-client (Python)

Official Python client for the Astorie public API (`/v1`). Sync and async, fully typed.

> **Beta.** Built against the API v0.1 **draft** contract. Shapes can change before 1.0.

## Install

```bash
pip install astorie-client
```

Current version: **0.9.1**.

**Base URL is required.** There is no default yet: pass `base_url=` or set
`ASTORIE_BASE_URL=https://astorie.ai/api/gateway` (the client appends `/v1/...`).

Python 3.10+ (tested on 3.10 and 3.13). Imported as `astorie_client`.

## Quick start

Before you start: there is no starter credit. In the Astorie Gateway console, top up $5 in
Billing and create an API key with the `jobs:create` and `jobs:read` scopes.

```bash
pip install astorie-client==0.9.1
export ASTORIE_API_KEY=ast_gw_... ASTORIE_BASE_URL=https://astorie.ai/api/gateway
```

```python
from astorie_client import Astorie

client = Astorie()  # reads ASTORIE_API_KEY and ASTORIE_BASE_URL

result = client.run(
    "google/nano-banana-2",
    {"prompt": "A red chair on a white background", "aspect_ratio": "1:1", "resolution": "1K", "output_format": "png"},
    max_charge_amount="0.100000",  # your spending ceiling, a decimal string
)
job = result.job
if job["status"] == "succeeded":
    print([asset["url"] for asset in job["output"]["assets"]])
else:
    print(job["status"], job.get("error"))
```

Async: `from astorie_client import AsyncAstorie` — same methods, awaited, with
`async with AsyncAstorie() as client:`.

Use it from server code only; never ship an API key to a browser.

## Methods

| Method | `/v1` call |
|---|---|
| `list_models()` / `get_model(model)` | `GET /v1/models`, `GET /v1/capabilities?model=<model ID>` (the exact ID from `list_models()`, e.g. `google/nano-banana-2`) |
| `quote(model, input)` / `get_quote(id)` | `POST /v1/quotes` (optional price preview), `GET /v1/quotes/{id}` |
| `submit(model, input, max_charge_amount=..., idempotency_key=..., quote_id=..., client_reference_id=..., webhook_url=...)` | `POST /v1/jobs` → `Submission(job, idempotency_key, replayed)` |
| `get_job(id)` / `list_jobs(limit=, cursor=)` | `GET /v1/jobs/{id}`, `GET /v1/jobs` |
| `cancel(id)` | `POST /v1/jobs/{id}/cancel` → the job |
| `wait(id, timeout=, poll_interval=)` | polls `get_job` until `succeeded` / `failed` / `canceled` |
| `run(model, input, ...)` | `submit` then `wait`, same job and key |
| `get_account()` / `get_balance()` / `list_ledger(after_seq=, limit=)` | account reads |
| `get_usage(start=, end=)` | charged spend per UTC day, model and API key (`YYYY-MM-DD`, `end` not included). **From 0.9.1** |
| `upload_file(path_or_bytes, mime_type=..., filename=..., idempotency_key=...)` | `POST /v1/files`, then PUT the bytes to storage → `FileAllocation(file, idempotency_key, replayed)` |
| `create_file(filename, mime_type, size_bytes, idempotency_key=...)` | `POST /v1/files` only (allocation; you PUT the bytes yourself) |
| `download_asset(asset_or_url, path=...)` | GET a result asset's `url` → `bytes` (also written to `path` when given) |

`get_balance()`, `list_ledger()` and `get_usage()` need a key with the `wallet:read` scope. A console
key has it only if an owner turned on **May read balance and usage** when creating it. Any other key
gets `403 scope_denied`. You can also open Billing in the console.

## Input files

Inputs that take media accept either a public `https` URL or a `file_id` you uploaded:

```python
uploaded = client.upload_file("chair.png", mime_type="image/png")  # mime_type is sent as given
client.run(
    "google/nano-banana-2",
    {
        "prompt": "The same chair in blue",
        "aspect_ratio": "auto",
        "resolution": "1K",
        "output_format": "png",
        "images": [{"file_id": uploaded.file["file_id"]}],
    },
    max_charge_amount="0.100000",
)
```

`upload_file()` takes a path (which also names the file) or `bytes` plus `filename=`. It
allocates the file, then PUTs the bytes straight to object storage with exactly the headers the
server returned; your API key is never sent to storage. The upload is write-once: to recover an
uncertain upload, call `upload_file()` again with the same `idempotency_key` (the allocation
replays and an existing object counts as uploaded). Storage refusing the PUT (expired URL,
wrong size) raises `UploadError` with `.status`, `.file_id` and `.idempotency_key`. Uploaded
inputs are kept 7 days.

## Results

Each finished job lists its outputs in `job["output"]["assets"]`, each with a `url`.
`download_asset()` fetches the bytes; result URLs need no credentials, so your API key is never
sent to the asset host:

```python
job = client.get_job("job_...")
client.download_asset(job["output"]["assets"][0], path="result.png")
```

Network errors, 429 and 5xx are retried; an expired or missing result raises `DownloadError`
with `.status`.

## Behaviour you can rely on

- **Pass-through.** Responses are returned as the server sent them (`TypedDict`s; unknown
  fields and statuses are kept). The client never computes prices, re-maps states or decides
  billing. Money is always a six-decimal string; passing a `float` raises `TypeError`.
- **Spending authorization is yours.** `max_charge_amount` is never defaulted. Omit it only if
  your account or key has a standing per-request limit; otherwise the server answers
  `400 spend_limit_required`.
- **Idempotent submit.** Every `submit()` sends an `Idempotency-Key` (generated unless you pass
  one), reuses it for every retry, returns it in `Submission.idempotency_key` and puts it on
  every error. To recover an uncertain submit, call `submit()` again with that key: you get the
  original job, never a second purchase, and `Submission.replayed` is `True`. The SDK never
  creates a new job after a failure.
- **Retries.** Up to 3, with backoff and jitter, honouring `Retry-After`. The server's
  `error.retryable` flag decides; without one, network errors, timeouts, `429` and `5xx` retry.
  Invalid input, auth, payment and conflict errors are never retried.
- **`wait()`** returns the job when execution is terminal — a `failed` job is a return value,
  not an exception. It ignores stale (lower `version`) responses. On local timeout it raises
  `WaitTimeoutError` with `.job_id` and `.job`: **the job was not cancelled** and may still be
  charged. `run()` also puts `.idempotency_key` on it.
- **`cancel()`** records intent. `cancel_requested` is not `canceled`: call `wait()` for the
  outcome. Cancelling a job that already succeeded or failed raises `JobNotCancelableError`.
  Cancel has no idempotency key, so on that 409 the client re-reads the job once: if an earlier
  attempt whose response was lost did record the cancel, you get the job back instead.

## Billing

You are charged only when a job succeeds. Failed, expired and lost jobs are refunded in full,
automatically. Cancelling a job before our gateway accepts it is free; once the gateway has
accepted it, the job is charged. A partial batch is charged for the outputs it delivered; a job
with no outcome an hour after it was sent fails and is refunded.

## Errors

All errors derive from `AstorieError`. HTTP errors derive from `APIStatusError` and carry
`status`, `code`, `message`, `retryable`, `details`, `request_id`, `job_id`,
`retry_after_seconds`, `body` and `idempotency_key`:

`InvalidRequestError` (400/413/415/422), `AuthenticationError` (401), `PaymentRequiredError`
(402) › `InsufficientFundsError`, `PermissionDeniedError` (403), `NotFoundError` (404),
`ConflictError` (409) › `IdempotencyKeyConflictError`, `JobNotCancelableError`, `GoneError`
(410), `RateLimitError` (429), `ServerError` (5xx). Transport failures raise
`APIConnectionError` / `APITimeoutError`; a refused storage upload raises `UploadError`;
a webhook that fails verification raises `WebhookVerificationError`.

## Verify webhooks

Jobs submitted with `webhook_url` get one signed POST when they finish (`job.completed`,
`job.failed` or `job.canceled`), signed with [Standard Webhooks](https://www.standardwebhooks.com).
Verify it against the **raw** body with the secret from the developer console:

```python
from astorie_client import WebhookVerificationError, verify_webhook

event = verify_webhook(raw_body, request.headers, os.environ["ASTORIE_WEBHOOK_SECRET"])
```

It checks the HMAC-SHA256 signature in constant time, rejects timestamps more than
`tolerance_seconds` (default 300) away, and raises `WebhookVerificationError` otherwise. During a
secret rotation pass both secrets as a list. Delivery is at least once: dedupe on the
`webhook-id` header. Retries send the same body, so an old event can be out of date, for example
about billing. Read the job again with `get_job()`: the higher `version` is newer. Download files you
want to keep.

If `5xx` or retryable errors persist, check the [status page](https://astorie.instatus.com) for a
known incident before retrying further.

## Configuration

`Astorie(api_key=, base_url=, timeout=60.0, max_retries=3, auth=, http_client=)`.
`timeout` applies per phase (connect, read, write), so a long upload is not cut off while it
progresses; it bounds every API call, also when you pass your own `http_client`. `auth` is a callable returning request headers; it replaces API-key auth and is the
extension point for account authorization later. An `http_client` you pass is used for its
transport only on the storage upload: its default headers, auth, cookies and base URL are never
sent to storage.

## Development

```bash
cd packages/sdk-python
python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"   # .venv/bin on macOS/Linux
.venv/Scripts/python -m pytest        # shared contract cases (sync + async) + e2e vs the stub
.venv/Scripts/python -m mypy
.venv/Scripts/python -m build && .venv/Scripts/python -m twine check dist/*
```

The shared fixtures and stub live in `packages/sdk-fixtures/` (see its README).

"""Smoke test of astorie-client against the REAL business API (the app's /api/gateway/v1), not
the mock. It spends real wallet money: every paid job is capped by ASTORIE_SMOKE_MAX_CHARGE, the
plan and worst-case spend are printed first, and nothing runs without --yes.

    pip install -e packages/sdk-python
    ASTORIE_BASE_URL=https://<staging-host>/api/gateway ASTORIE_API_KEY=<test key> \\
      python packages/sdk-python/scripts/real_api_smoke.py --yes

Same steps, environment variables and key requirements as
packages/sdk-js/scripts/real-api-smoke.mjs; see that file's header.
"""

from __future__ import annotations

import json
import os
import sys
import time
from decimal import Decimal
from typing import Any, Callable

import astorie_client
from astorie_client import Astorie

ARGS = set(sys.argv[1:])
IMAGE_MODEL = os.environ.get("ASTORIE_SMOKE_IMAGE_MODEL", "openai/gpt-image-2.5-flare")
IMAGE_INPUT = json.loads(os.environ.get("ASTORIE_SMOKE_IMAGE_INPUT", '{"prompt":"A red chair on a white background","aspect_ratio":"1:1","resolution":"1K","quality":"low"}'))
VIDEO_MODEL = os.environ.get("ASTORIE_SMOKE_VIDEO_MODEL", "vidu/vidu-q3-turbo-t2v")
VIDEO_INPUT = json.loads(os.environ.get("ASTORIE_SMOKE_VIDEO_INPUT", '{"prompt":"Waves at night","aspect_ratio":"16:9","resolution":"540p","duration":1}'))
MAX_CHARGE = os.environ.get("ASTORIE_SMOKE_MAX_CHARGE", "0.100000")
TIMEOUT = float(os.environ.get("ASTORIE_SMOKE_TIMEOUT_MS", "300000")) / 1000
PROBE_FILE_KEY = "astorie-smoke-scope-probe-v1"
PAID_JOBS = 3  # image, video, video to cancel (the replay must not buy a fourth)


def usd(value: Decimal) -> str:
    return f"{value:.6f}"


print(
    f"astorie-client {astorie_client.__version__} real-API smoke against "
    f"{os.environ.get('ASTORIE_BASE_URL', '(ASTORIE_BASE_URL unset)')}"
)
print(f"  image: {IMAGE_MODEL} {json.dumps(IMAGE_INPUT)}")
print(f"  video: {VIDEO_MODEL} {json.dumps(VIDEO_INPUT)}")
print(
    f"  at most {PAID_JOBS} paid jobs, each capped at {MAX_CHARGE} USD: "
    f"worst case {usd(Decimal(MAX_CHARGE) * PAID_JOBS)} USD"
)
if "--yes" not in ARGS:
    print("Dry plan only. Re-run with --yes to spend from this account.")
    sys.exit(2)

client = Astorie()
results: list[tuple[str, str, str]] = []
charged: list[str] = []  # jobs this run paid for, read back after they are terminal
state: dict[str, Any] = {}
denied: list[str] = []


def step(name: str, fn: Callable[[], str | None]) -> None:
    started = time.monotonic()
    try:
        outcome, note = "PASS", fn() or ""
    except astorie_client.APIStatusError as exc:
        outcome, note = "FAIL", f"{exc.status} {exc.code} ({exc.request_id})"
        if isinstance(exc, astorie_client.PermissionDeniedError):
            denied.append(name)
    except Exception as exc:  # noqa: BLE001 - a smoke run reports every failure and goes on
        outcome, note = "FAIL", f"{type(exc).__name__}: {exc}"
    results.append((name, outcome, note))
    print(f"{outcome:<4} {name} {note} [{int((time.monotonic() - started) * 1000)} ms]")


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def raises(fn: Callable[[], Any], error_type: type[Exception]) -> Exception:
    try:
        fn()
    except error_type as exc:
        return exc
    raise AssertionError(f"expected {error_type.__name__}, but the call succeeded")


opts: dict[str, Any] = {"max_charge_amount": MAX_CHARGE}
wait_opts: dict[str, Any] = {"timeout": TIMEOUT, "poll_interval": 1.0}

# -- free checks (no admission, no money) ---------------------------------------------------


def bad_key() -> str:
    with Astorie(api_key="not-a-real-key", max_retries=0) as bad:
        exc = raises(bad.get_balance, astorie_client.AuthenticationError)
    assert isinstance(exc, astorie_client.APIStatusError)
    return f"{exc.status} {exc.code}"


def list_models() -> str:
    ids = [m["id"] for m in client.list_models()["data"]]
    missing = [m for m in (IMAGE_MODEL, VIDEO_MODEL) if m not in ids]
    return f"{len(ids)} models" + (f"; not listed (may still be priced): {', '.join(missing)}" if missing else "")


def balance_before() -> str:
    state["before"] = client.get_balance()
    return f"available {state['before']['available_amount']}, reserved {state['before']['reserved_amount']}"


def invalid_input() -> str:
    exc = raises(lambda: client.submit(IMAGE_MODEL, {"not_a_field": True}, **opts), astorie_client.InvalidRequestError)
    assert isinstance(exc, astorie_client.APIStatusError)
    return f"{exc.status} {exc.code} {exc.details}"


step("bad key is AuthenticationError", bad_key)
step("list models", list_models)
step("balance before", balance_before)
step("invalid input is InvalidRequestError, not retried, not charged", invalid_input)

# -- the rest of the surface, free: a missing scope (403) stops the run before any money moves -

def probe_file() -> str:
    allocation = client.create_file("probe.png", "image/png", 1, idempotency_key=PROBE_FILE_KEY)
    return f"{allocation.file['file_id']}{' (replayed)' if allocation.replayed else ''}"


ENDPOINTS: list[tuple[str, Callable[[], Any]]] = [
    ("capabilities (get_model)", lambda: client.get_model(IMAGE_MODEL)),
    ("job list (list_jobs)", lambda: client.list_jobs(limit=1)),
    ("ledger (list_ledger)", lambda: client.list_ledger(limit=1)),
    ("usage (get_usage)", lambda: client.get_usage()),
]
for name, call in ENDPOINTS:

    def answered(call: Callable[[], Any] = call) -> str:
        call()
        return "answered"

    step(name, answered)
step("file allocation, one per account (create_file)", probe_file)
if denied:
    print("A scope is missing (403 above); stopping before any paid job.")
    sys.exit(1)

# -- paid flows ------------------------------------------------------------------------------


def quote() -> str:
    q = client.quote(IMAGE_MODEL, IMAGE_INPUT)
    expect(q.get("object") == "quote" and bool(q.get("max_charge_amount")), "quote shape")
    expect(client.get_quote(q["id"])["id"] == q["id"], "get_quote returns the same quote")
    return f"{q['id']} quoted {q['quoted_amount']}, max {q['max_charge_amount']}"


def image() -> str:
    result = client.run(IMAGE_MODEL, IMAGE_INPUT, **opts, **wait_opts)
    state["image"] = result
    charged.append(result.job["id"])
    expect(result.job["status"] == "succeeded", f"status {result.job['status']} {result.job.get('error')}")
    assets = result.job.get("output", {}).get("assets", [])
    expect(len(assets) > 0, "no output assets")
    return f"{result.job['id']} {assets[0].get('url', '(no url)')}"


def download_image() -> str:
    first = state.get("image")
    if first is None:
        raise AssertionError("needs the image job")
    data = client.download_asset(first.job["output"]["assets"][0])
    expect(len(data) > 0, "empty download")
    return f"{len(data)} bytes"


def replay() -> str:
    first = state.get("image")
    if first is None:
        raise AssertionError("needs the image job")
    again = client.submit(IMAGE_MODEL, IMAGE_INPUT, idempotency_key=first.idempotency_key, **opts)
    expect(again.replayed and again.job["id"] == first.job["id"], f"replayed={again.replayed} id={again.job['id']}")
    return f"replayed {again.job['id']}"


def video() -> str:
    result = client.run(VIDEO_MODEL, VIDEO_INPUT, **opts, **wait_opts)
    charged.append(result.job["id"])
    expect(result.job["status"] == "succeeded", f"status {result.job['status']} {result.job.get('error')}")
    assets = result.job.get("output", {}).get("assets", [])
    expect(len(assets) > 0, "no output assets")
    data = client.download_asset(assets[0])
    expect(len(data) > 0, "empty download")
    return f"{result.job['id']} {assets[0].get('url', '(no url)')}, downloaded {len(data)} bytes"


def cancel() -> str:
    job = client.submit(VIDEO_MODEL, VIDEO_INPUT, **opts).job
    charged.append(job["id"])
    try:
        canceled = client.cancel(job["id"])
        message = f' "{canceled["message"]}"' if canceled.get("message") else ""
        intent = f"{canceled['status']}{message}"
        expect(canceled["status"] in ("cancel_requested", "canceled"), f"cancel returned {canceled['status']}")
    except astorie_client.JobNotCancelableError:
        # The job may finish before the cancel lands; that is a valid outcome, not a failure.
        intent = "already final (409 job_not_cancelable)"
    final = client.wait(job["id"], **wait_opts)
    expect(final["status"] in astorie_client.TERMINAL_STATUSES, f"not terminal: {final['status']}")
    return (
        f"{job['id']}: {intent} -> {final['status']}, "
        f"billing {final['billing']['state']} charged {final['billing']['charged_amount']}"
    )


def balance_after() -> str:
    before = state.get("before")
    if before is None:
        raise AssertionError("needs the balance before")
    spent = Decimal(0)
    for job_id in charged:
        job = client.get_job(job_id)
        expect(job["billing"]["state"] != "reserved", f"{job_id} still reserved")
        spent += Decimal(job["billing"]["charged_amount"])
    after = client.get_balance()
    drop = Decimal(before["available_amount"]) - Decimal(after["available_amount"])
    reserved_delta = Decimal(after["reserved_amount"]) - Decimal(before["reserved_amount"])
    # Another client spending from the same account at the same time breaks this check.
    expect(drop == spent, f"available dropped {usd(drop)} but jobs charged {usd(spent)}")
    expect(reserved_delta == 0, f"reserved changed by {usd(reserved_delta)}")
    return f"spent {usd(spent)} USD across {len(charged)} jobs; available {after['available_amount']}"


step("quote, then read it back", quote)
step("image: submit and wait", image)
step("image: download the result from the asset host", download_image)
step("image: same key replays the original job, nothing new bought", replay)
step("video: submit and wait", video)
step("cancel: intent recorded, outcome read separately", cancel)
step("balance after: drop equals what the jobs charged, nothing left reserved", balance_after)

failed = [r for r in results if r[1] == "FAIL"]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
client.close()
sys.exit(1 if failed else 0)

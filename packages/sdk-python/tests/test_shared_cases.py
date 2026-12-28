"""Runs every case in packages/sdk-fixtures/cases.json through both the sync and the async
client. packages/sdk-js runs the same file."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from conftest import API_KEY, BASE_URL, CASES, OPENAPI, AsyncTransport, Script, SyncTransport

import astorie_client
from astorie_client import AsyncAstorie, Astorie, FileAllocation, Submission

API_HOST = httpx.URL(BASE_URL).host


def assert_subset(actual: Any, expected: Any, path: str = "$") -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path}: expected object, got {actual!r}"
        for key, value in expected.items():
            assert key in actual, f"{path}.{key}: missing"
            assert_subset(actual[key], value, f"{path}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list), f"{path}: expected array, got {actual!r}"
        assert len(actual) >= len(expected), f"{path}: too short"
        for i, value in enumerate(expected):
            assert_subset(actual[i], value, f"{path}[{i}]")
    else:
        assert actual == expected, f"{path}: {actual!r} != {expected!r}"


def call_args(call: dict[str, Any]) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
    op = call["op"]
    ms = lambda key: call[key] / 1000  # noqa: E731
    submit_kwargs = {
        k: call[k]
        for k in ("max_charge_amount", "idempotency_key", "quote_id", "client_reference_id")
        if k in call
    }
    if op == "quote":
        return "quote", (call["model"], call["input"]), {}
    if op == "submit":
        return "submit", (call["model"], call["input"]), submit_kwargs
    if op == "run":
        kwargs = dict(submit_kwargs, timeout=ms("timeout_ms"), poll_interval=ms("poll_interval_ms"))
        return "run", (call["model"], call["input"]), kwargs
    if op == "wait":
        return "wait", (call["job_id"],), {"timeout": ms("timeout_ms"), "poll_interval": ms("poll_interval_ms")}
    if op in ("get_job", "cancel"):
        return op, (call["job_id"],), {}
    if op == "get_model":
        return op, (call["model"],), {}
    if op == "get_quote":
        return op, (call["quote_id"],), {}
    if op == "list_jobs":
        return op, (), {k: call[k] for k in ("limit", "cursor") if k in call}
    if op == "list_ledger":
        return op, (), {k: call[k] for k in ("after_seq", "through_seq", "limit") if k in call}
    if op == "get_usage":
        return op, (), {k: call[k] for k in ("start", "end") if k in call}
    if op in ("list_models", "get_account", "get_balance"):
        return op, (), {}
    key = {"idempotency_key": call["idempotency_key"]} if "idempotency_key" in call else {}
    if op == "create_file":
        return op, (call["filename"], call["mime_type"], call["size_bytes"]), key
    if op == "download_asset":
        return op, (call["url"],), {}
    if op == "upload_file":
        return op, (bytes(call["data_bytes"]),), dict(key, filename=call["filename"], mime_type=call["mime_type"])
    raise AssertionError(f"unknown op {op}")


def run_case(case: dict[str, Any], mode: str) -> tuple[Script, Any, BaseException | None]:
    script = Script(case["responses"], case.get("repeat_last", False))
    options = dict(api_key=API_KEY, base_url=BASE_URL, _retry_base_delay=0)
    if "max_retries" in case.get("client", {}):
        options["max_retries"] = case["client"]["max_retries"]
    method, args, kwargs = call_args(case["call"])
    result: Any = None
    error: BaseException | None = None
    if mode == "sync":
        client = Astorie(http_client=httpx.Client(transport=SyncTransport(script)), _sleep=script.sleep, **options)
        try:
            result = getattr(client, method)(*args, **kwargs)
        except astorie_client.AstorieError as exc:
            error = exc
    else:

        async def go() -> Any:
            http = httpx.AsyncClient(transport=AsyncTransport(script))
            client = AsyncAstorie(http_client=http, _sleep=script.async_sleep, **options)
            try:
                return await getattr(client, method)(*args, **kwargs)
            finally:
                await http.aclose()

        try:
            result = asyncio.run(go())
        except astorie_client.AstorieError as exc:
            error = exc
    return script, result, error


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_shared_case(case: dict[str, Any], mode: str) -> None:
    script, result, error = run_case(case, mode)
    expect = case["expect"]
    requests = script.requests

    # API requests are "METHOD /path"; anything else (the storage PUT) is "METHOD host/path".
    def label(r: httpx.Request) -> str:
        host = "" if r.url.host == API_HOST else r.url.host
        return f"{r.method} {host}{r.url.raw_path.decode().split('?')[0]}"

    seen = [label(r) for r in requests]
    api = [r for r in requests if r.url.host == API_HOST]
    storage = [r for r in requests if r.url.host != API_HOST]
    if "requests" in expect:
        assert seen == expect["requests"]
    if "only_requests" in expect:
        assert seen and set(seen) <= set(expect["only_requests"]), seen
    if "first_request" in expect:
        assert seen[0] == expect["first_request"]
    if "post_count" in expect:
        assert sum(s.startswith("POST ") for s in seen) == expect["post_count"], seen
    if "query" in expect:
        assert dict(requests[0].url.params) == expect["query"]
    for request in api:
        assert request.headers["authorization"] == f"Bearer {API_KEY}"
    for request in storage:
        assert "authorization" not in request.headers, "API key sent to storage"
    if "storage_put" in expect:
        assert storage
        for request in storage:
            for name, value in expect["storage_put"]["headers"].items():
                assert request.headers.get(name) == value, name
            assert len(request.content) == expect["storage_put"]["body_bytes"]

    keys = [r.headers.get("idempotency-key") for r in api]
    if expect.get("same_idempotency_key"):
        assert keys[0] and all(k == keys[0] for k in keys), keys
    if "idempotency_key_equals" in expect:
        assert all(k == expect["idempotency_key_equals"] for k in keys), keys
    if expect.get("no_idempotency_key"):
        assert all(k is None for k in keys), keys
    if "request_body" in expect:
        assert_subset(json.loads(requests[0].content), expect["request_body"])
    for field in expect.get("request_body_omits", []):
        assert field not in json.loads(requests[0].content)
    for wanted in expect.get("sleeps_ms_include", []):
        assert wanted in script.sleeps_ms, script.sleeps_ms

    if "error" in expect:
        want = expect["error"]
        assert error is not None, f"expected {want['type']}, got result {result!r}"
        assert type(error).__name__ == want["type"], repr(error)
        for base in want.get("base_types", []):
            assert isinstance(error, getattr(astorie_client, base))
        for field in ("status", "code", "retryable", "request_id", "job_id", "last_status", "file_id"):
            if field in want:
                assert getattr(error, field) == want[field], field
        if want.get("carries_idempotency_key"):
            assert getattr(error, "idempotency_key") == keys[0]
        return

    assert error is None, repr(error)
    if isinstance(result, Submission):
        if expect.get("result_returns_sent_idempotency_key"):
            assert result.idempotency_key == keys[0]
        result = {"job": result.job, "idempotency_key": result.idempotency_key, "replayed": result.replayed}
    if isinstance(result, bytes):
        result = {"bytes": len(result)}
    if isinstance(result, FileAllocation):
        if expect.get("result_returns_sent_idempotency_key"):
            assert result.idempotency_key == keys[0]
        result = {"file": result.file, "idempotency_key": result.idempotency_key, "replayed": result.replayed}
    if "result" in expect:
        assert_subset(result, expect["result"])


def test_terminal_statuses_are_the_contracts_final_job_statuses() -> None:
    # Job, JobResponse and JobCancelAccepted all take their fields from JobFields.
    statuses = set(OPENAPI["components"]["schemas"]["JobFields"]["properties"]["status"]["enum"])
    assert astorie_client.TERMINAL_STATUSES <= statuses
    assert statuses - astorie_client.TERMINAL_STATUSES == {"queued", "running", "cancel_requested"}


def test_every_contract_error_status_has_a_type() -> None:
    error_statuses = {
        int(status)
        for path in OPENAPI["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict)
        for status in operation.get("responses", {})
        if status.isdigit() and int(status) >= 400
    }
    for status in error_statuses:
        cls = astorie_client._errors.error_class_for(status, None)
        assert cls is not astorie_client.APIStatusError, status

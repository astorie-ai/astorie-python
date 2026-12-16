"""Python-specific behaviour the shared table cannot express."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

import httpx
import pytest

import astorie_client
from astorie_client import AsyncAstorie, Astorie

JOB = {"object": "job", "id": "job_1", "status": "queued", "version": 1}


def client(handler: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> Astorie:
    options: dict[str, Any] = {"api_key": "test-key-not-real", "base_url": "http://sdk-test.invalid/"}
    options.update(kwargs)
    return Astorie(http_client=httpx.Client(transport=httpx.MockTransport(handler)), _retry_base_delay=0, **options)


def test_each_submit_gets_a_fresh_key() -> None:
    keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        return httpx.Response(202, json=JOB)

    c = client(handler)
    first = c.submit("demo/image-v1", {"prompt": "a"}, max_charge_amount="1.000000")
    second = c.submit("demo/image-v1", {"prompt": "a"}, max_charge_amount="1.000000")
    assert first.idempotency_key == keys[0] != keys[1] == second.idempotency_key


def test_money_must_be_a_string() -> None:
    c = client(lambda request: httpx.Response(202, json=JOB))
    with pytest.raises(TypeError, match="decimal string"):
        c.submit("demo/image-v1", {"prompt": "a"}, max_charge_amount=0.1)  # type: ignore[arg-type]


def test_trailing_slash_in_base_url_is_normalised() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={})

    client(handler).get_balance()
    assert paths == ["/v1/balance"]


def test_auth_hook_replaces_the_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASTORIE_API_KEY", raising=False)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={})

    Astorie(
        base_url="http://sdk-test.invalid",
        auth=lambda: {"Authorization": "Bearer from-hook"},
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    ).get_account()
    assert seen == ["Bearer from-hook"]


def test_missing_configuration_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASTORIE_API_KEY", raising=False)
    monkeypatch.delenv("ASTORIE_BASE_URL", raising=False)
    with pytest.raises(astorie_client.AstorieError, match="API key"):
        Astorie(base_url="http://sdk-test.invalid")
    with pytest.raises(astorie_client.AstorieError, match="base URL"):
        Astorie(api_key="test-key-not-real")


def test_env_configuration_and_the_key_never_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTORIE_API_KEY", "env-key-not-real")
    monkeypatch.setenv("ASTORIE_BASE_URL", "http://sdk-test.invalid")
    c = Astorie()
    assert "env-key-not-real" not in repr(c) + repr(c._config) + repr(vars(c))


@pytest.mark.parametrize("bad", ["", ".", ".."])
def test_path_segments_cannot_escape(bad: str) -> None:
    c = client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(astorie_client.AstorieError):
        c.get_job(bad)


def test_slash_in_an_id_stays_inside_its_segment() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path.decode())
        return httpx.Response(200, json=JOB)

    client(handler).get_job("../balance")
    assert paths == ["/v1/jobs/..%2Fbalance"]


def test_request_timeout_is_typed_retried_and_keeps_the_key() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("scripted", request=request)

    with pytest.raises(astorie_client.APITimeoutError) as info:
        client(handler, max_retries=1).submit("demo/image-v1", {"prompt": "a"}, max_charge_amount="1.000000")
    assert calls == 2
    assert info.value.idempotency_key


def test_timeout_bounds_api_calls_even_with_a_caller_http_client() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json=JOB)

    sync_http = httpx.Client(transport=httpx.MockTransport(handler), timeout=1.0)
    with Astorie(api_key="test-key-not-real", base_url="http://sdk-test.invalid", timeout=42.0, http_client=sync_http) as c:
        c.get_job("job_1")

    async def go() -> None:
        async_http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=1.0)
        async with AsyncAstorie(
            api_key="test-key-not-real", base_url="http://sdk-test.invalid", timeout=42.0, http_client=async_http
        ) as c:
            await c.get_job("job_1")

    asyncio.run(go())
    assert [t["read"] for t in seen] == [42.0, 42.0]


def test_async_client_shares_the_contract() -> None:
    async def go() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(202, json=JOB)

        async with AsyncAstorie(
            api_key="test-key-not-real",
            base_url="http://sdk-test.invalid",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ) as c:
            submission = await c.submit("demo/image-v1", {"prompt": "a"}, max_charge_amount="1.000000")
            assert submission.job["id"] == "job_1" and submission.idempotency_key

    asyncio.run(go())


ALLOCATION = {
    "api_version": "v1",
    "object": "input_file_upload",
    "file_id": "file_1",
    "status": "awaiting_upload",
    "upload": {
        "method": "PUT",
        "url": "https://uploads.example.invalid/input/file_1?signature=DEMO",
        "headers": {"Content-Type": "image/png", "If-None-Match": "*"},
        "expires_at": "2026-10-28T23:55:00Z",
    },
}


def _storage_recorder(puts: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "uploads.example.invalid":
            puts.append(request)
            return httpx.Response(200)
        return httpx.Response(201, json=ALLOCATION)

    return handler


# A pre-authenticated http_client: none of its defaults may reach object storage.
PRE_AUTHENTICATED: dict[str, Any] = {
    "headers": {"Authorization": "Bearer leaked", "X-Tenant": "t1"},
    "auth": httpx.BasicAuth("user", "secret"),
    "cookies": {"session": "s1"},
}


def _assert_bare_storage_put(puts: list[httpx.Request]) -> None:
    assert len(puts) == 1
    put = puts[0]
    assert "authorization" not in put.headers and "x-tenant" not in put.headers and "cookie" not in put.headers
    assert (put.headers["content-type"], put.headers["if-none-match"]) == ("image/png", "*")
    assert put.content == b"\x00" * 8


def test_upload_put_ignores_a_pre_authenticated_http_client() -> None:
    puts: list[httpx.Request] = []
    http = httpx.Client(transport=httpx.MockTransport(_storage_recorder(puts)), **PRE_AUTHENTICATED)
    with Astorie(api_key="test-key-not-real", base_url="http://sdk-test.invalid", http_client=http) as c:
        c.upload_file(b"\x00" * 8, filename="a.png", mime_type="image/png")
    _assert_bare_storage_put(puts)


def test_async_upload_put_ignores_a_pre_authenticated_http_client() -> None:
    puts: list[httpx.Request] = []

    async def go() -> None:
        http = httpx.AsyncClient(transport=httpx.MockTransport(_storage_recorder(puts)), **PRE_AUTHENTICATED)
        async with AsyncAstorie(api_key="test-key-not-real", base_url="http://sdk-test.invalid", http_client=http) as c:
            await c.upload_file(b"\x00" * 8, filename="a.png", mime_type="image/png")

    asyncio.run(go())
    _assert_bare_storage_put(puts)


def test_status_types_derive_from_api_status_error() -> None:
    for name in [
        "InvalidRequestError",
        "AuthenticationError",
        "PaymentRequiredError",
        "InsufficientFundsError",
        "PermissionDeniedError",
        "NotFoundError",
        "ConflictError",
        "IdempotencyKeyConflictError",
        "JobNotCancelableError",
        "GoneError",
        "RateLimitError",
        "ServerError",
    ]:
        assert issubclass(getattr(astorie_client, name), astorie_client.APIStatusError)


def _get_job_error(response: httpx.Response) -> astorie_client.APIStatusError:
    with pytest.raises(astorie_client.APIStatusError) as raised:
        client(lambda request: response, max_retries=0).get_job("job_1")
    return raised.value


def test_request_id_from_json_body_ends_the_message() -> None:
    body = {"error": {"code": "not_found", "message": "No such job."}, "request_id": "req_body"}
    error = _get_job_error(httpx.Response(404, json=body, headers={"x-request-id": "req_header"}))
    assert error.request_id == "req_body"
    assert str(error) == "No such job. (request_id req_body)"
    assert error.message == "No such job."


def test_request_id_falls_back_to_header_when_body_is_not_json() -> None:
    error = _get_job_error(httpx.Response(404, text="Bad gateway", headers={"x-request-id": "req_header"}))
    assert error.request_id == "req_header"
    assert str(error) == "HTTP 404 (request_id req_header)"


def test_message_unchanged_without_request_id() -> None:
    assert str(_get_job_error(httpx.Response(404, text="Bad gateway"))) == "HTTP 404"

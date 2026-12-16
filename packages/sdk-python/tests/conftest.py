"""Loads the shared fixtures (packages/sdk-fixtures) and the contract (docs/api-platform) and
turns a case's scripted responses into httpx transports. packages/sdk-js reads the same files."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from typing import Any

import httpx

FIXTURES = Path(__file__).resolve().parents[2] / "sdk-fixtures"
CONTRACT = Path(__file__).resolve().parents[3] / "docs" / "api-platform"
EXAMPLES = {
    case["id"]: case
    for case in json.loads((CONTRACT / "API_V0_1_EXAMPLES.json").read_text(encoding="utf-8"))["cases"]
}
OPENAPI = json.loads((CONTRACT / "API_V0_1_OPENAPI.json").read_text(encoding="utf-8"))
CASES = json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))["cases"]
API_KEY = "test-key-not-real"
BASE_URL = "http://sdk-test.invalid"


def build_response(spec: dict[str, Any], request: httpx.Request) -> httpx.Response:
    if spec.get("network_error"):
        raise httpx.ConnectError("scripted network error", request=request)
    headers: dict[str, str] = {}
    body: Any = spec.get("body")
    status = spec.get("status")
    if "example" in spec:
        example = EXAMPLES[spec["example"]]["response"]
        headers.update(example.get("headers", {}))
        body = copy.deepcopy(example["example"]["value"])
        status = status or example["status"]
    if "patch" in spec:
        body.update(spec["patch"])
    headers.update(spec.get("headers", {}))
    if "raw_body" in spec:
        return httpx.Response(status, headers=headers, text=spec["raw_body"])
    return httpx.Response(status, headers=headers, json=body)


class Script:
    def __init__(self, responses: list[dict[str, Any]], repeat_last: bool) -> None:
        self.responses = responses
        self.repeat_last = repeat_last
        self.requests: list[httpx.Request] = []
        self.sleeps_ms: list[float] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        index = len(self.requests)
        self.requests.append(request)
        if index >= len(self.responses):
            if not self.repeat_last:
                raise AssertionError(f"unexpected extra request #{index + 1}: {request.method} {request.url}")
            index = len(self.responses) - 1
        return build_response(self.responses[index], request)

    # Records the requested delay but never really waits more than 20 ms, so a 15 s
    # Retry-After is observable without slowing the suite.
    def sleep(self, seconds: float) -> None:
        self.sleeps_ms.append(round(seconds * 1000))
        time.sleep(min(seconds, 0.02))

    async def async_sleep(self, seconds: float) -> None:
        self.sleeps_ms.append(round(seconds * 1000))
        await asyncio.sleep(min(seconds, 0.02))


class SyncTransport(httpx.BaseTransport):
    def __init__(self, script: Script) -> None:
        self.script = script

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self.script.respond(request)


class AsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, script: Script) -> None:
        self.script = script

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self.script.respond(request)

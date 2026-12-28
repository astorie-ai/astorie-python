"""Transport-independent pieces shared by the sync and async clients: configuration,
request construction, error typing and retry/poll timing. No network I/O happens here."""

from __future__ import annotations

import json
import os
import random
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union
from urllib.parse import quote

from astorie_client._errors import APIConnectionError, APIStatusError, AstorieError, error_class_for
from astorie_client._version import __version__
from astorie_client.types import TERMINAL_STATUSES, Job

DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_RETRIES = 3  # API v0.1 section 7: at most three transient retries
MAX_BACKOFF = 8.0
MAX_RETRY_AFTER = 60.0
# Job statuses showing a cancel was recorded; see ``cancel()``.
CANCEL_TOOK_EFFECT = frozenset({"cancel_requested", "canceled"})
# Statuses retried when the response carries no ``error.retryable`` flag (e.g. a proxy page).
FALLBACK_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

AuthHook = Callable[[], Mapping[str, str]]
"""Returns the auth headers for each request. The extension point for account authorization
later; the default sends ``Authorization: Bearer <api_key>``."""


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    params: Optional[dict[str, str]] = None
    json: Optional[dict[str, Any]] = None
    idempotency_key: Optional[str] = None


@dataclass
class Config:
    base_url: str
    auth: AuthHook
    timeout: float
    max_retries: int
    retry_base_delay: float = 0.5

    def __repr__(self) -> str:  # never show the auth hook's credential
        return f"Config(base_url={self.base_url!r})"

    def headers(self, request: Request) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": f"astorie-python/{__version__}"}
        headers.update(self.auth())
        if request.idempotency_key is not None:
            headers["Idempotency-Key"] = request.idempotency_key
        return headers

    def url(self, request: Request) -> str:
        return self.base_url + request.path


def resolve_config(
    *,
    api_key: Optional[str],
    base_url: Optional[str],
    auth: Optional[AuthHook],
    timeout: float,
    max_retries: int,
    retry_base_delay: float,
) -> Config:
    if auth is None:
        key = api_key or os.environ.get("ASTORIE_API_KEY")
        if not key:
            raise AstorieError("No API key: pass api_key= or set ASTORIE_API_KEY.")
        auth = lambda: {"Authorization": f"Bearer {key}"}  # noqa: E731 - key stays in the closure
    base_url = base_url or os.environ.get("ASTORIE_BASE_URL")
    if not base_url:
        # No default until the public endpoint is announced.
        raise AstorieError("No base URL: pass base_url= or set ASTORIE_BASE_URL.")
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    return Config(
        base_url=base_url.rstrip("/"),
        auth=auth,
        timeout=timeout,
        max_retries=max_retries,
        retry_base_delay=retry_base_delay,
    )


def segment(value: str, name: str) -> str:
    """Percent-encode one path segment: resource IDs are opaque and must stay one segment."""
    if not isinstance(value, str) or value in ("", ".", ".."):
        raise AstorieError(f"Invalid {name}: {value!r}")
    return quote(value, safe="")


def money(value: Optional[str], name: str) -> Optional[str]:
    """Money crosses the wire as an exact decimal string. Refuse floats rather than round."""
    if value is not None and not isinstance(value, str):
        raise TypeError(f"{name} must be a decimal string such as '1.000000', not {type(value).__name__}")
    return value


def compact(**fields: Any) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


def query(**fields: Any) -> Optional[dict[str, str]]:
    params = {k: str(v) for k, v in fields.items() if v is not None}
    return params or None


# -- requests (one per /v1 operation) -------------------------------------------------------


def list_models() -> Request:
    return Request("GET", "/v1/models")


def get_model(model: str) -> Request:
    """Capabilities by the exact model ID, as a query parameter: no slug is derived."""
    if not isinstance(model, str) or not model:
        raise AstorieError(f"Invalid model: {model!r}")
    return Request("GET", "/v1/capabilities", params={"model": model})


def create_quote(model: str, input: Mapping[str, Any], funding_source: str, capability_version: Optional[str]) -> Request:
    body = compact(
        model=model, input=dict(input), funding_source=funding_source, capability_version=capability_version
    )
    return Request("POST", "/v1/quotes", json=body)


def get_quote(quote_id: str) -> Request:
    return Request("GET", f"/v1/quotes/{segment(quote_id, 'quote_id')}")


def submit(
    model: str,
    input: Mapping[str, Any],
    *,
    idempotency_key: Optional[str],
    max_charge_amount: Optional[str],
    quote_id: Optional[str],
    pricing_mode: Optional[str],
    capability_version: Optional[str],
    client_reference_id: Optional[str],
    webhook_url: Optional[str] = None,
) -> Request:
    key = idempotency_key or str(uuid.uuid4())
    body = compact(
        model=model,
        input=dict(input),
        max_charge_amount=money(max_charge_amount, "max_charge_amount"),
        quote_id=quote_id,
        pricing_mode=pricing_mode,
        capability_version=capability_version,
        client_reference_id=client_reference_id,
        webhook_url=webhook_url,
    )
    return Request("POST", "/v1/jobs", json=body, idempotency_key=key)


def create_file(filename: str, mime_type: str, size_bytes: int, *, idempotency_key: Optional[str]) -> Request:
    body = {"filename": filename, "mime_type": mime_type, "size_bytes": size_bytes}
    return Request("POST", "/v1/files", json=body, idempotency_key=idempotency_key or str(uuid.uuid4()))


def read_upload(data: Union[bytes, str, os.PathLike[str]], filename: Optional[str]) -> tuple[bytes, str]:
    """Bytes and filename for ``upload_file()``: a path is read, and names the file by default."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        if not filename:
            raise ValueError("filename is required when uploading bytes")
        return bytes(data), filename
    path = Path(data)
    return path.read_bytes(), filename or path.name


def asset_url(asset: Union[Mapping[str, Any], str]) -> str:
    """The URL of a result asset (``job["output"]["assets"][i]``) or a URL given directly."""
    url = asset if isinstance(asset, str) else asset.get("url")
    if not isinstance(url, str) or not url:
        raise AstorieError("This asset has no url (expired or not available); read the job again.")
    return url


def upload_outcome(status: int, attempt: int, replayed: bool) -> str:
    """``"done"``, ``"retry"`` or ``"fail"`` for a storage PUT answer. The object is write-once:
    a 412 after an earlier attempt, or on a replayed allocation, means the bytes are there."""
    if 200 <= status < 300 or (status == 412 and (attempt > 0 or replayed)):
        return "done"
    return "retry" if status in FALLBACK_RETRY_STATUSES else "fail"


def get_job(job_id: str) -> Request:
    return Request("GET", f"/v1/jobs/{segment(job_id, 'job_id')}")


def list_jobs(limit: Optional[int], cursor: Optional[str]) -> Request:
    return Request("GET", "/v1/jobs", params=query(limit=limit, cursor=cursor))


def cancel(job_id: str) -> Request:
    return Request("POST", f"/v1/jobs/{segment(job_id, 'job_id')}/cancel")


def get_account() -> Request:
    return Request("GET", "/v1/account")


def get_balance() -> Request:
    return Request("GET", "/v1/balance")


def list_ledger(after_seq: Optional[int], through_seq: Optional[int], limit: Optional[int]) -> Request:
    return Request("GET", "/v1/ledger", params=query(after_seq=after_seq, through_seq=through_seq, limit=limit))


def get_usage(start: Optional[str], end: Optional[str]) -> Request:
    return Request("GET", "/v1/usage", params=query(start=start, end=end))


# -- responses ------------------------------------------------------------------------------


def parse_body(content: bytes, text: Callable[[], str]) -> Any:
    if not content:
        return None
    try:
        return json.loads(content)
    except ValueError:
        return text()


def status_error(
    status: int, headers: Mapping[str, str], body: Any, idempotency_key: Optional[str]
) -> APIStatusError:
    envelope: dict[str, Any] = body if isinstance(body, dict) else {}
    raw_info = envelope.get("error")
    info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
    details = info.get("details")
    code = _str(info.get("code"))
    retryable = info.get("retryable") if isinstance(info.get("retryable"), bool) else None
    retry_after = _seconds(info.get("retry_after_seconds"))
    if retry_after is None:
        retry_after = parse_retry_after(headers.get("retry-after"))
    cls = error_class_for(status, code)
    return cls(
        _str(info.get("message")) or f"HTTP {status}",
        status=status,
        code=code,
        retryable=retryable,
        details=details if isinstance(details, list) else [],
        request_id=_str(envelope.get("request_id")) or headers.get("x-request-id"),
        job_id=_str(envelope.get("job_id")),
        retry_after_seconds=retry_after,
        body=body,
        idempotency_key=idempotency_key,
    )


def should_retry(error: AstorieError) -> bool:
    """The server's ``retryable`` flag decides; the status code only when there is none."""
    if isinstance(error, APIConnectionError):
        return True
    if isinstance(error, APIStatusError):
        if error.retryable is not None:
            return error.retryable
        return error.status in FALLBACK_RETRY_STATUSES
    return False


def retry_delay(error: AstorieError, attempt: int, base: float, header_retry_after: Optional[float]) -> float:
    """Seconds before retry ``attempt + 1``: ``Retry-After`` header, else the body's
    ``retry_after_seconds``, else exponential backoff with jitter."""
    hinted = header_retry_after
    if hinted is None and isinstance(error, APIStatusError):
        hinted = error.retry_after_seconds
    if hinted is not None:
        return min(hinted, MAX_RETRY_AFTER)
    delay: float = min(base * float(2**attempt), MAX_BACKOFF)
    return delay * random.uniform(0.5, 1.0)


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        return None  # HTTP-date form: fall back to the body hint or backoff


def is_replay(headers: Mapping[str, str]) -> bool:
    return headers.get("x-idempotent-replay") == "true"


def is_terminal(job: Job) -> bool:
    return job.get("status") in TERMINAL_STATUSES


class JobTracker:
    """Keeps the newest job projection. API v0.1 section 5: clients ignore lower versions."""

    def __init__(self) -> None:
        self.latest: Optional[Job] = None

    def observe(self, job: Job) -> Job:
        if self.latest is not None:
            seen, new = self.latest.get("version"), job.get("version")
            if isinstance(seen, int) and isinstance(new, int) and new < seen:
                return self.latest
        self.latest = job
        return job


class PollSchedule:
    """Bounded polling with backoff and jitter."""

    def __init__(self, poll_interval: float, max_poll_interval: float) -> None:
        self.interval = poll_interval
        self.max_interval = max(max_poll_interval, poll_interval)

    def next(self, remaining: float) -> float:
        delay = min(self.interval * random.uniform(0.8, 1.0), remaining)
        self.interval = min(self.interval * 1.5, self.max_interval)
        return max(delay, 0.0)


def _str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _seconds(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(float(value), 0.0)
    return None

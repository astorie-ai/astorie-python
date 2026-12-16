from __future__ import annotations

from typing import Any, Optional


class AstorieError(Exception):
    """Base class for every error this package raises."""


class APIConnectionError(AstorieError):
    """No trustworthy HTTP response (DNS, refused, reset, TLS). The outcome of a submit is
    unknown: recover it with the same ``idempotency_key``."""

    def __init__(self, message: str, *, idempotency_key: Optional[str] = None) -> None:
        super().__init__(message)
        self.idempotency_key = idempotency_key


class APITimeoutError(APIConnectionError):
    """A single HTTP request exceeded the client's request timeout."""


class APIStatusError(AstorieError):
    """The server answered with a non-success status.

    Every field comes from the server's error envelope (API v0.1 section 7) verbatim;
    ``body`` keeps the whole parsed response for anything this version does not model.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int,
        code: Optional[str],
        retryable: Optional[bool],
        details: list[Any],
        request_id: Optional[str],
        job_id: Optional[str],
        retry_after_seconds: Optional[float],
        body: Any,
        idempotency_key: Optional[str] = None,
    ) -> None:
        super().__init__(message if request_id is None else f"{message} (request_id {request_id})")
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details
        self.request_id = request_id
        self.job_id = job_id
        self.retry_after_seconds = retry_after_seconds
        self.body = body
        self.idempotency_key = idempotency_key


class InvalidRequestError(APIStatusError):
    """400 / 413 / 415 / 422: correct the request; never retried."""


class AuthenticationError(APIStatusError):
    """401."""


class PaymentRequiredError(APIStatusError):
    """402: funds, key budget, debt or price ceiling. See ``code``."""


class InsufficientFundsError(PaymentRequiredError):
    """402 ``insufficient_funds``."""


class PermissionDeniedError(APIStatusError):
    """403."""


class NotFoundError(APIStatusError):
    """404, identical for absent and foreign resources."""


class ConflictError(APIStatusError):
    """409: inspect the existing resource; the SDK never creates a replacement job."""


class IdempotencyKeyConflictError(ConflictError):
    """409 ``idempotency_key_conflict``: the key was used for a different request."""


class JobNotCancelableError(ConflictError):
    """409 ``job_not_cancelable``: the job already has a final outcome; see ``job_id``."""


class GoneError(APIStatusError):
    """410, e.g. ``quote_expired``."""


class RateLimitError(APIStatusError):
    """429 ``rate_limited`` / ``queue_full``."""


class ServerError(APIStatusError):
    """5xx. For a submit the outcome may be unknown: recover with the same key."""


class UploadError(AstorieError):
    """Object storage refused the upload PUT (expired URL, wrong headers, size mismatch, ...).

    The file was allocated but holds no bytes: call ``upload_file()`` again with
    ``idempotency_key``, or with a new key once the URL has expired. ``body`` is storage's own
    (usually plain-text) answer."""

    def __init__(self, message: str, *, status: int, file_id: str, idempotency_key: str, body: str) -> None:
        super().__init__(message)
        self.status = status
        self.file_id = file_id
        self.idempotency_key = idempotency_key
        self.body = body


class DownloadError(AstorieError):
    """Fetching a result asset failed (expired or deleted result, storage error). Nothing was
    charged by the download itself. ``body`` is the asset host's own (usually plain-text)
    answer."""

    def __init__(self, message: str, *, status: int, url: str, body: str) -> None:
        super().__init__(message)
        self.status = status
        self.url = url
        self.body = body


class WaitTimeoutError(AstorieError):
    """``wait()``/``run()`` gave up locally. The job was NOT cancelled and may still finish,
    and may still be charged. Resume with ``job_id`` (and, for ``run()``,
    ``idempotency_key``)."""

    def __init__(
        self,
        job_id: str,
        last_status: Optional[str],
        timeout: float,
        *,
        job: Any = None,
        idempotency_key: Optional[str] = None,
    ) -> None:
        super().__init__(
            f"Job {job_id} did not reach a terminal status within {timeout}s "
            f"(last status: {last_status}). It was not cancelled."
        )
        self.job_id = job_id
        self.last_status = last_status
        self.timeout = timeout
        self.job = job
        self.idempotency_key = idempotency_key


class WebhookVerificationError(AstorieError):
    """A webhook request failed verification: missing headers, stale timestamp or no matching
    signature."""


# Only codes whose meaning a caller branches on get their own type; the rest keep the
# status type with ``code`` set. Keep in step with packages/sdk-js/src/errors.ts.
_BY_CODE: dict[str, type[APIStatusError]] = {
    "insufficient_funds": InsufficientFundsError,
    "idempotency_key_conflict": IdempotencyKeyConflictError,
    "job_not_cancelable": JobNotCancelableError,
}

_BY_STATUS: dict[int, type[APIStatusError]] = {
    400: InvalidRequestError,
    401: AuthenticationError,
    402: PaymentRequiredError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    410: GoneError,
    413: InvalidRequestError,
    415: InvalidRequestError,
    422: InvalidRequestError,
    429: RateLimitError,
}


def error_class_for(status: int, code: Optional[str]) -> type[APIStatusError]:
    if status >= 500:
        return ServerError
    by_code = _BY_CODE.get(code) if code is not None else None
    by_status = _BY_STATUS.get(status, APIStatusError)
    return by_code if by_code is not None and issubclass(by_code, by_status) else by_status

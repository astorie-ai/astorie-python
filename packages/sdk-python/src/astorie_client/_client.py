from __future__ import annotations

import dataclasses
import os
import time
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Mapping, Optional, Union, cast

import httpx

from astorie_client import _base
from astorie_client._base import AuthHook, Request
from astorie_client._errors import (
    APIConnectionError,
    APITimeoutError,
    AstorieError,
    DownloadError,
    JobNotCancelableError,
    UploadError,
    WaitTimeoutError,
)
from astorie_client.types import (
    Account,
    Asset,
    Balance,
    FileAllocation,
    InputFileUpload,
    Job,
    JobList,
    LedgerPage,
    ModelCapabilities,
    ModelList,
    Quote,
    Submission,
    UsageReport,
)


class Astorie:
    """Synchronous client for the Astorie public API (``/v1``).

    A thin wrapper: it sends requests reliably and returns what the server says. It never
    computes prices, re-maps job states or decides billing, and it never creates a new job on
    its own after a failure.
    """

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = _base.DEFAULT_TIMEOUT,
        max_retries: int = _base.DEFAULT_MAX_RETRIES,
        auth: Optional[AuthHook] = None,
        http_client: Optional[httpx.Client] = None,
        _retry_base_delay: float = 0.5,
        _sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = _base.resolve_config(
            api_key=api_key,
            base_url=base_url,
            auth=auth,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=_retry_base_delay,
        )
        self._sleep = _sleep
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout)

    def __repr__(self) -> str:
        return f"Astorie(base_url={self._config.base_url!r})"

    # -- models and quotes ----------------------------------------------------------------

    def list_models(self) -> ModelList:
        return cast(ModelList, self._send(_base.list_models()))

    def get_model(self, model: str) -> ModelCapabilities:
        """Capabilities for ``model``: the exact ID from ``list_models()``, the same value
        ``submit()`` takes (``GET /v1/capabilities?model=...``)."""
        return cast(ModelCapabilities, self._send(_base.get_model(model)))

    def quote(
        self,
        model: str,
        input: Mapping[str, Any],
        *,
        funding_source: str = "api_wallet",
        capability_version: Optional[str] = None,
    ) -> Quote:
        """Optional price preview. Reserves no money."""
        return cast(Quote, self._send(_base.create_quote(model, input, funding_source, capability_version)))

    def get_quote(self, quote_id: str) -> Quote:
        return cast(Quote, self._send(_base.get_quote(quote_id)))

    # -- jobs -----------------------------------------------------------------------------

    def submit(
        self,
        model: str,
        input: Mapping[str, Any],
        *,
        max_charge_amount: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        quote_id: Optional[str] = None,
        pricing_mode: Optional[str] = None,
        capability_version: Optional[str] = None,
        client_reference_id: Optional[str] = None,
        webhook_url: Optional[str] = None,
    ) -> Submission:
        """Start one paid job.

        ``max_charge_amount`` is your spending ceiling as a decimal string; omit it only when
        your account or key carries a standing per-request limit. Every retry reuses one
        ``Idempotency-Key`` (generated unless you pass one); it is returned on success and
        carried by every error, so an uncertain outcome can be recovered without buying twice.
        """
        request = _base.submit(
            model,
            input,
            idempotency_key=idempotency_key,
            max_charge_amount=max_charge_amount,
            quote_id=quote_id,
            pricing_mode=pricing_mode,
            capability_version=capability_version,
            client_reference_id=client_reference_id,
            webhook_url=webhook_url,
        )
        body, headers = self._exchange(request)
        return Submission(
            job=cast(Job, body),
            idempotency_key=cast(str, request.idempotency_key),
            replayed=_base.is_replay(headers),
        )

    def get_job(self, job_id: str) -> Job:
        return cast(Job, self._send(_base.get_job(job_id)))

    def list_jobs(self, *, limit: Optional[int] = None, cursor: Optional[str] = None) -> JobList:
        return cast(JobList, self._send(_base.list_jobs(limit, cursor)))

    def cancel(self, job_id: str) -> Job:
        """Record cancellation intent. Returns the job: ``cancel_requested`` is not cancelled,
        so read the outcome with ``wait()``. Raises ``JobNotCancelableError`` if the job already
        succeeded or failed."""
        try:
            return cast(Job, self._send(_base.cancel(job_id)))
        except JobNotCancelableError as exc:
            # Cancel carries no Idempotency-Key. If an earlier attempt landed but its response was
            # lost, the retry can get 409; the job then reads cancel_requested/canceled and the
            # cancel held.
            try:
                job = self.get_job(job_id)
            except AstorieError:
                raise exc from None
            if job.get("status") in _base.CANCEL_TOOK_EFFECT:
                return job
            raise

    def wait(
        self,
        job_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
        max_poll_interval: float = 10.0,
    ) -> Job:
        """Poll until the job's execution status is terminal and return it, failed jobs
        included. On local timeout raises ``WaitTimeoutError``; the job is NOT cancelled."""
        tracker = _base.JobTracker()
        schedule = _base.PollSchedule(poll_interval, max_poll_interval)
        deadline = time.monotonic() + timeout
        while True:
            job = tracker.observe(self.get_job(job_id))
            if _base.is_terminal(job):
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WaitTimeoutError(job_id, job.get("status"), timeout, job=job)
            self._sleep(schedule.next(remaining))

    def run(
        self,
        model: str,
        input: Mapping[str, Any],
        *,
        max_charge_amount: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        quote_id: Optional[str] = None,
        client_reference_id: Optional[str] = None,
        webhook_url: Optional[str] = None,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
        max_poll_interval: float = 10.0,
    ) -> Submission:
        """``submit()`` then ``wait()`` on the same job and key. Creates no extra work."""
        submission = self.submit(
            model,
            input,
            max_charge_amount=max_charge_amount,
            idempotency_key=idempotency_key,
            quote_id=quote_id,
            client_reference_id=client_reference_id,
            webhook_url=webhook_url,
        )
        try:
            job = self.wait(
                submission.job["id"],
                timeout=timeout,
                poll_interval=poll_interval,
                max_poll_interval=max_poll_interval,
            )
        except WaitTimeoutError as exc:
            exc.idempotency_key = submission.idempotency_key
            raise
        return dataclasses.replace(submission, job=job)

    # -- input files ----------------------------------------------------------------------

    def create_file(
        self, filename: str, mime_type: str, size_bytes: int, *, idempotency_key: Optional[str] = None
    ) -> FileAllocation:
        """Allocate an input file and its presigned upload URL. Uploads no bytes; see
        ``upload_file()``."""
        request = _base.create_file(filename, mime_type, size_bytes, idempotency_key=idempotency_key)
        body, headers = self._exchange(request)
        return FileAllocation(
            file=cast(InputFileUpload, body),
            idempotency_key=cast(str, request.idempotency_key),
            replayed=_base.is_replay(headers),
        )

    def upload_file(
        self,
        data: Union[bytes, str, os.PathLike[str]],
        *,
        mime_type: str,
        filename: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> FileAllocation:
        """Allocate an input file, then PUT the bytes straight to object storage with the
        returned headers. ``data`` is bytes or a path (which also names the file by default).

        Returns once storage has the bytes; use ``{"file_id": result.file["file_id"]}`` in a
        job's input. ``mime_type`` is sent as given, never guessed. Your API key is never sent
        to storage. Raises ``UploadError`` when storage refuses the PUT."""
        content, name = _base.read_upload(data, filename)
        allocation = self.create_file(name, mime_type, len(content), idempotency_key=idempotency_key)
        file_id, upload = allocation.file["file_id"], allocation.file["upload"]
        attempt = 0
        while True:
            error: AstorieError
            try:
                # A standalone request: the http_client's default headers, auth, cookies and
                # base_url never reach storage. Only its transport (proxies, TLS) is shared.
                put = httpx.Request(
                    upload["method"],
                    upload["url"],
                    content=content,
                    headers=upload["headers"],
                    extensions={"timeout": httpx.Timeout(self._config.timeout).as_dict()},
                )
                response = self._http.send(put, auth=None)
            except httpx.TimeoutException as exc:
                error = APITimeoutError(f"Upload timed out: {exc}", idempotency_key=allocation.idempotency_key)
            except httpx.TransportError as exc:
                error = APIConnectionError(
                    f"Connection error during upload: {exc}", idempotency_key=allocation.idempotency_key
                )
            else:
                outcome = _base.upload_outcome(response.status_code, attempt, allocation.replayed)
                if outcome == "done":
                    return allocation
                error = UploadError(
                    f"Upload of {file_id} failed with HTTP {response.status_code}",
                    status=response.status_code,
                    file_id=file_id,
                    idempotency_key=allocation.idempotency_key,
                    body=response.text,
                )
                if outcome == "fail":
                    raise error
            if attempt >= self._config.max_retries:
                raise error
            self._sleep(_base.retry_delay(error, attempt, self._config.retry_base_delay, None))
            attempt += 1

    # -- results --------------------------------------------------------------------------

    def download_asset(
        self, asset: Union[Asset, str], *, path: Union[str, os.PathLike[str], None] = None
    ) -> bytes:
        """Fetch a result asset's bytes from its ``url`` (pass the asset from
        ``job["output"]["assets"]``, or the URL itself) and, with ``path``, also write them there.

        Result URLs need no credentials, so your API key is never sent to the asset host.
        Network errors, 429 and 5xx are retried; anything else raises ``DownloadError``."""
        url = _base.asset_url(asset)
        attempt = 0
        while True:
            error: AstorieError
            try:
                # Standalone, like the upload PUT: no client-level headers, auth or cookies.
                get = httpx.Request(
                    "GET", url, extensions={"timeout": httpx.Timeout(self._config.timeout).as_dict()}
                )
                response = self._http.send(get, auth=None)
            except httpx.TimeoutException as exc:
                error = APITimeoutError(f"Download timed out: {exc}")
            except httpx.TransportError as exc:
                error = APIConnectionError(f"Connection error during download: {exc}")
            else:
                if response.is_success:
                    if path is not None:
                        Path(path).write_bytes(response.content)
                    return response.content
                error = DownloadError(
                    f"Download failed with HTTP {response.status_code}",
                    status=response.status_code,
                    url=url,
                    body=response.text,
                )
                if response.status_code not in _base.FALLBACK_RETRY_STATUSES:
                    raise error
            if attempt >= self._config.max_retries:
                raise error
            self._sleep(_base.retry_delay(error, attempt, self._config.retry_base_delay, None))
            attempt += 1

    # -- account --------------------------------------------------------------------------

    def get_account(self) -> Account:
        return cast(Account, self._send(_base.get_account()))

    def get_balance(self) -> Balance:
        return cast(Balance, self._send(_base.get_balance()))

    def list_ledger(
        self, *, after_seq: Optional[int] = None, through_seq: Optional[int] = None, limit: Optional[int] = None
    ) -> LedgerPage:
        return cast(LedgerPage, self._send(_base.list_ledger(after_seq, through_seq, limit)))

    def get_usage(self, *, start: Optional[str] = None, end: Optional[str] = None) -> UsageReport:
        return cast(UsageReport, self._send(_base.get_usage(start, end)))

    # -- lifecycle ------------------------------------------------------------------------

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> Astorie:
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        self.close()

    # -- transport ------------------------------------------------------------------------

    def _send(self, request: Request) -> Any:
        return self._exchange(request)[0]

    def _exchange(self, request: Request) -> tuple[Any, httpx.Headers]:
        config = self._config
        attempt = 0
        while True:
            header_retry_after: Optional[float] = None
            error: AstorieError
            try:
                response = self._http.request(
                    request.method,
                    config.url(request),
                    params=request.params,
                    json=request.json,
                    headers=config.headers(request),
                    # The configured timeout, also when the caller passes its own http_client.
                    timeout=config.timeout,
                )
            except httpx.TimeoutException as exc:
                error = APITimeoutError(f"Request timed out: {exc}", idempotency_key=request.idempotency_key)
            except httpx.TransportError as exc:
                error = APIConnectionError(f"Connection error: {exc}", idempotency_key=request.idempotency_key)
            else:
                body = _base.parse_body(response.content, lambda: response.text)
                if response.is_success:
                    return body, response.headers
                error = _base.status_error(response.status_code, response.headers, body, request.idempotency_key)
                header_retry_after = _base.parse_retry_after(response.headers.get("retry-after"))

            if attempt >= config.max_retries or not _base.should_retry(error):
                raise error
            self._sleep(_base.retry_delay(error, attempt, config.retry_base_delay, header_retry_after))
            attempt += 1

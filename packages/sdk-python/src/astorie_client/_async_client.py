from __future__ import annotations

import asyncio
import dataclasses
import os
import time
from pathlib import Path
from types import TracebackType
from typing import Any, Awaitable, Callable, Mapping, Optional, Union, cast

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


class AsyncAstorie:
    """Asynchronous client for the Astorie public API (``/v1``). Same methods, semantics and
    errors as ``Astorie``; see its docstrings."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = _base.DEFAULT_TIMEOUT,
        max_retries: int = _base.DEFAULT_MAX_RETRIES,
        auth: Optional[AuthHook] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        _retry_base_delay: float = 0.5,
        _sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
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
        self._http = http_client or httpx.AsyncClient(timeout=timeout)

    def __repr__(self) -> str:
        return f"AsyncAstorie(base_url={self._config.base_url!r})"

    async def list_models(self) -> ModelList:
        return cast(ModelList, await self._send(_base.list_models()))

    async def get_model(self, model: str) -> ModelCapabilities:
        return cast(ModelCapabilities, await self._send(_base.get_model(model)))

    async def quote(
        self,
        model: str,
        input: Mapping[str, Any],
        *,
        funding_source: str = "api_wallet",
        capability_version: Optional[str] = None,
    ) -> Quote:
        return cast(Quote, await self._send(_base.create_quote(model, input, funding_source, capability_version)))

    async def get_quote(self, quote_id: str) -> Quote:
        return cast(Quote, await self._send(_base.get_quote(quote_id)))

    async def submit(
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
        body, headers = await self._exchange(request)
        return Submission(
            job=cast(Job, body),
            idempotency_key=cast(str, request.idempotency_key),
            replayed=_base.is_replay(headers),
        )

    async def get_job(self, job_id: str) -> Job:
        return cast(Job, await self._send(_base.get_job(job_id)))

    async def list_jobs(self, *, limit: Optional[int] = None, cursor: Optional[str] = None) -> JobList:
        return cast(JobList, await self._send(_base.list_jobs(limit, cursor)))

    async def cancel(self, job_id: str) -> Job:
        try:
            return cast(Job, await self._send(_base.cancel(job_id)))
        except JobNotCancelableError as exc:
            try:
                job = await self.get_job(job_id)
            except AstorieError:
                raise exc from None
            if job.get("status") in _base.CANCEL_TOOK_EFFECT:
                return job
            raise

    async def wait(
        self,
        job_id: str,
        *,
        timeout: float = 600.0,
        poll_interval: float = 1.0,
        max_poll_interval: float = 10.0,
    ) -> Job:
        tracker = _base.JobTracker()
        schedule = _base.PollSchedule(poll_interval, max_poll_interval)
        deadline = time.monotonic() + timeout
        while True:
            job = tracker.observe(await self.get_job(job_id))
            if _base.is_terminal(job):
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WaitTimeoutError(job_id, job.get("status"), timeout, job=job)
            await self._sleep(schedule.next(remaining))

    async def run(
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
        submission = await self.submit(
            model,
            input,
            max_charge_amount=max_charge_amount,
            idempotency_key=idempotency_key,
            quote_id=quote_id,
            client_reference_id=client_reference_id,
            webhook_url=webhook_url,
        )
        try:
            job = await self.wait(
                submission.job["id"],
                timeout=timeout,
                poll_interval=poll_interval,
                max_poll_interval=max_poll_interval,
            )
        except WaitTimeoutError as exc:
            exc.idempotency_key = submission.idempotency_key
            raise
        return dataclasses.replace(submission, job=job)

    async def create_file(
        self, filename: str, mime_type: str, size_bytes: int, *, idempotency_key: Optional[str] = None
    ) -> FileAllocation:
        request = _base.create_file(filename, mime_type, size_bytes, idempotency_key=idempotency_key)
        body, headers = await self._exchange(request)
        return FileAllocation(
            file=cast(InputFileUpload, body),
            idempotency_key=cast(str, request.idempotency_key),
            replayed=_base.is_replay(headers),
        )

    async def upload_file(
        self,
        data: Union[bytes, str, os.PathLike[str]],
        *,
        mime_type: str,
        filename: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> FileAllocation:
        content, name = _base.read_upload(data, filename)
        allocation = await self.create_file(name, mime_type, len(content), idempotency_key=idempotency_key)
        file_id, upload = allocation.file["file_id"], allocation.file["upload"]
        attempt = 0
        while True:
            error: AstorieError
            try:
                put = httpx.Request(
                    upload["method"],
                    upload["url"],
                    content=content,
                    headers=upload["headers"],
                    extensions={"timeout": httpx.Timeout(self._config.timeout).as_dict()},
                )
                response = await self._http.send(put, auth=None)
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
            await self._sleep(_base.retry_delay(error, attempt, self._config.retry_base_delay, None))
            attempt += 1

    async def download_asset(
        self, asset: Union[Asset, str], *, path: Union[str, os.PathLike[str], None] = None
    ) -> bytes:
        url = _base.asset_url(asset)
        attempt = 0
        while True:
            error: AstorieError
            try:
                get = httpx.Request(
                    "GET", url, extensions={"timeout": httpx.Timeout(self._config.timeout).as_dict()}
                )
                response = await self._http.send(get, auth=None)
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
            await self._sleep(_base.retry_delay(error, attempt, self._config.retry_base_delay, None))
            attempt += 1

    async def get_account(self) -> Account:
        return cast(Account, await self._send(_base.get_account()))

    async def get_balance(self) -> Balance:
        return cast(Balance, await self._send(_base.get_balance()))

    async def list_ledger(
        self, *, after_seq: Optional[int] = None, through_seq: Optional[int] = None, limit: Optional[int] = None
    ) -> LedgerPage:
        return cast(LedgerPage, await self._send(_base.list_ledger(after_seq, through_seq, limit)))

    async def get_usage(self, *, start: Optional[str] = None, end: Optional[str] = None) -> UsageReport:
        return cast(UsageReport, await self._send(_base.get_usage(start, end)))

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncAstorie:
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        await self.aclose()

    async def _send(self, request: Request) -> Any:
        return (await self._exchange(request))[0]

    async def _exchange(self, request: Request) -> tuple[Any, httpx.Headers]:
        config = self._config
        attempt = 0
        while True:
            header_retry_after: Optional[float] = None
            error: AstorieError
            try:
                response = await self._http.request(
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
            await self._sleep(_base.retry_delay(error, attempt, config.retry_base_delay, header_retry_after))
            attempt += 1

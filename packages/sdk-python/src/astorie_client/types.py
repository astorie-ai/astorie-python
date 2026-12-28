"""Response shapes from API v0.1 (``API_V0_1_OPENAPI.json``).

All of them are open: the server may add fields and enum values at any time and the client
passes them through untouched, so statuses and codes are typed as ``str``. Money is always an
exact six-decimal string such as ``"0.100000"``; never convert it to ``float``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, TypedDict, Union


class ErrorDetail(TypedDict, total=False):
    field: str
    reason: str


class JobError(TypedDict, total=False):
    code: str  # invalid_input | content_policy | timeout | generation_failed | internal_error | queue_expired
    message: str
    retryable: bool  # a NEW job with the same input may succeed; never an automatic retry
    details: list[ErrorDetail]


class Asset(TypedDict, total=False):
    id: str
    type: str  # image | video | audio | 3d | world | file
    mime_type: str
    url: str
    expires_at: str
    url_expires_at: str
    width: int
    height: int


class JobOutput(TypedDict, total=False):
    availability: str  # not_ready | available | expired | deleted
    assets: list[Asset]
    content: list[dict[str, Any]]


class JobBilling(TypedDict, total=False):
    currency: str
    state: str  # reserved | settling | settled | released | disputed | reversed
    pricing_mode: str
    quote_id: Optional[str]
    list_amount: str  # price before the account discount
    discount_percent: float  # account discount in percent; 0 when there is none
    quoted_amount: Optional[str]
    accepted_max_charge_amount: str
    reserved_amount: str
    charged_amount: str
    released_amount: str
    reversed_amount: str


class Job(TypedDict, total=False):
    api_version: str
    object: str
    id: str
    account_id: str
    model: str
    model_revision: str
    sku_id: str
    status: str  # queued | running | cancel_requested | succeeded | failed | canceled
    version: int  # newer projections have higher versions; status is not monotonic
    client_reference_id: Optional[str]
    webhook_url: Optional[str]
    wait_reason: Optional[str]  # account_capacity | provider_capacity | recovery
    request_id: str  # on single-job responses: the response's X-Request-Id, not job identity
    message: str  # on a 202 cancel: guidance on refund vs charge; display it, never parse it
    output: JobOutput
    error: Optional[JobError]
    billing: JobBilling
    reconciliation: dict[str, Any]
    acceptance_pricing: dict[str, Any]
    waiting_expires_at: Optional[str]
    sent_at: Optional[str]
    started_at: Optional[str]
    completed_at: Optional[str]
    cancel_requested_at: Optional[str]
    create_request_id: Optional[str]
    created_at: str
    updated_at: str
    links: dict[str, str]


class JobList(TypedDict, total=False):
    api_version: str
    object: str
    data: list[Job]
    next_cursor: Optional[str]
    has_more: bool


class ModelProvider(TypedDict, total=False):
    """One company that can run a model, from its own published terms."""

    name: str
    legal_name: Optional[str]
    reseller: bool
    upstream_company: Optional[str]
    region: str
    storage_region: str
    input_retention_days: Union[int, str]
    output_retention_days: Union[int, str]
    used_for_training: str
    note: Optional[str]
    source_urls: list[str]
    checked_on: str


class Model(TypedDict, total=False):
    """The ``model`` of ``get_model()``: the pinned capability contract."""

    id: str
    model_revision: str
    sku_id: str
    media_type: str
    status: str
    input_schema: dict[str, Any]
    output_count: int
    pricing: dict[str, Any]
    policy_version: str
    providers: list[ModelProvider]


class CatalogModel(TypedDict, total=False):
    """One ``list_models()`` entry: the public catalog fields."""

    id: str  # pass this to get_model() and submit()
    model_revision: str
    name: str
    description: Optional[str]
    type: str  # image | video | audio | ...
    enabled: bool  # False: listed, but not offered
    input_schema: Optional[dict[str, Any]]
    output_schema: Optional[dict[str, Any]]
    price: Optional[dict[str, Any]]  # {currency, amount, unit}; None when not offered
    providers: list[ModelProvider]


class ModelList(TypedDict, total=False):
    """``list_models()``: unpaged, at most 200 entries."""

    api_version: str
    object: str
    data: list[CatalogModel]
    request_id: str


class ModelCapabilities(TypedDict, total=False):
    api_version: str
    object: str
    model: Model


class Quote(TypedDict, total=False):
    api_version: str
    object: str
    id: str
    status: str
    model: str
    currency: str
    list_amount: str  # price before the account discount
    discount_percent: float  # account discount in percent; 0 when there is none
    quoted_amount: str
    max_charge_amount: str
    expires_at: str
    consumed_by_job_id: Optional[str]


class Balance(TypedDict, total=False):
    api_version: str
    object: str
    account_id: str
    currency: str
    available_amount: str  # the only spendable amount
    reserved_amount: str
    total_usable_amount: str  # includes money committed to pending jobs; not "available"
    frozen_amount: str
    debt_amount: str
    funding_breakdown: list[dict[str, Any]]
    ledger_sequence: str
    as_of: str


class Account(TypedDict, total=False):
    api_version: str
    object: str
    id: str
    status: str
    limits: dict[str, Any]


class LedgerPage(TypedDict, total=False):
    api_version: str
    object: str
    data: list[dict[str, Any]]
    snapshot_seq: int
    next_after_seq: int
    has_more: bool


class UsageRow(TypedDict, total=False):
    date: str
    model: str
    api_key_id: str
    api_key_name: str
    api_key_last_four: str
    api_key_revoked: bool
    jobs: int
    spend: str


class UsageReport(TypedDict, total=False):
    api_version: str
    object: str
    account_id: str
    start: str
    end: str
    currency: str
    snapshot_seq: int
    total_spend: str
    total_jobs: int
    data: list[UsageRow]


class FileUploadTarget(TypedDict, total=False):
    method: str
    url: str
    headers: dict[str, str]  # send exactly these with the PUT
    expires_at: str


class InputFileUpload(TypedDict, total=False):
    """``POST /v1/files``: an allocation, not proof that bytes were uploaded."""

    api_version: str
    object: str
    file_id: str  # use as {"file_id": ...} in a job's input once the bytes are uploaded
    status: str
    upload: FileUploadTarget
    retention_days_after_upload: int
    provider_fetch_url_ttl_seconds: int


@dataclass(frozen=True)
class FileAllocation:
    """What ``create_file()`` and ``upload_file()`` return. Reuse ``idempotency_key`` to
    recover an uncertain upload without allocating a second file."""

    file: InputFileUpload
    idempotency_key: str
    #: True when the server answered from an earlier allocation with the same key.
    replayed: bool = False


@dataclass(frozen=True)
class Submission:
    """What ``submit()`` and ``run()`` return: the job and the ``Idempotency-Key`` that
    created it. Keep the key to recover an uncertain submit without buying twice."""

    job: Job
    idempotency_key: str
    #: True when the server answered from an earlier submit with the same key
    #: (``X-Idempotent-Replay: true``): no new job was created and nothing new was charged.
    replayed: bool = False


# Job statuses after which execution never changes (settlement and result availability
# still can). Must equal the Job.status values the contract marks terminal; a test checks it
# against the contract OpenAPI.
TERMINAL_STATUSES: frozenset[str] = frozenset({"succeeded", "failed", "canceled"})

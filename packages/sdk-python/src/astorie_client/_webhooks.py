from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping, Sequence
from typing import Literal, TypedDict

from astorie_client._errors import WebhookVerificationError
from astorie_client.types import Job


class WebhookEvent(TypedDict):
    type: Literal["job.completed", "job.failed", "job.canceled"]
    timestamp: str
    data: Job


def _b64decode(value: str) -> bytes | None:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def verify_webhook(
    payload: bytes | str,
    headers: Mapping[str, str],
    secret: str | Sequence[str],
    *,
    tolerance_seconds: int = 300,
    now: float | None = None,
) -> WebhookEvent:
    """Verify an Astorie webhook (Standard Webhooks) against the raw request body and return the
    parsed event. Pass every active secret during a rotation; dedupe on ``webhook-id``."""
    lowered = {key.lower(): value for key, value in headers.items()}
    msg_id = lowered.get("webhook-id")
    timestamp = lowered.get("webhook-timestamp")
    signatures = lowered.get("webhook-signature")
    if not msg_id or not timestamp or not signatures:
        raise WebhookVerificationError("Missing required webhook headers")
    if not re.fullmatch(r"[0-9]+", timestamp):
        raise WebhookVerificationError("Invalid webhook-timestamp header")
    current = int(time.time() if now is None else now)
    if abs(current - int(timestamp)) > tolerance_seconds:
        raise WebhookVerificationError("Webhook timestamp is outside the allowed tolerance")

    body = payload.encode() if isinstance(payload, str) else payload
    signed = f"{msg_id}.{timestamp}.".encode() + body
    candidates = [entry[3:] for entry in signatures.split(" ") if entry.startswith("v1,")]
    for s in [secret] if isinstance(secret, str) else secret:
        key = _b64decode(s.removeprefix("whsec_"))
        if key is None:
            raise WebhookVerificationError("Webhook secret is not valid base64")
        expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        if any(hmac.compare_digest(expected.encode(), candidate.encode()) for candidate in candidates):
            try:
                event: WebhookEvent = json.loads(body)
            except ValueError as exc:
                raise WebhookVerificationError("Webhook body is not valid JSON") from exc
            return event
    raise WebhookVerificationError("No matching webhook signature")

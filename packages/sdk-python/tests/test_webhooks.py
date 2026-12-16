from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
from standardwebhooks import Webhook

from astorie_client import AstorieError, WebhookVerificationError, verify_webhook

SECRET = "whsec_" + base64.b64encode(bytes([7]) * 32).decode()
OLD_SECRET = "whsec_" + base64.b64encode(bytes([9]) * 32).decode()
MSG_ID = "msg_job_1"
NOW = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
TS = str(int(NOW.timestamp()))
BODY = json.dumps(
    {
        "type": "job.completed",
        "timestamp": "2026-12-15T10:00:00.000Z",
        "data": {"object": "job", "id": "job_1", "status": "succeeded", "version": 3},
    }
)


def sign(secret: str, msg_id: str, timestamp: str, body: str) -> str:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    digest = hmac.new(key, f"{msg_id}.{timestamp}.{body}".encode(), hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def headers(signature: str, timestamp: str = TS) -> dict[str, str]:
    return {"webhook-id": MSG_ID, "webhook-timestamp": timestamp, "webhook-signature": signature}


def test_good_signature() -> None:
    event = verify_webhook(BODY, headers(sign(SECRET, MSG_ID, TS, BODY)), SECRET, now=NOW.timestamp())
    assert event["type"] == "job.completed"
    assert event["data"]["id"] == "job_1"


def test_bytes_mixed_case_headers_and_unprefixed_secret() -> None:
    h = {k.title(): v for k, v in headers(sign(SECRET, MSG_ID, TS, BODY)).items()}
    event = verify_webhook(BODY.encode(), h, SECRET.removeprefix("whsec_"), now=NOW.timestamp())
    assert event["data"]["status"] == "succeeded"


def test_tampered_body() -> None:
    tampered = BODY.replace("succeeded", "failed")
    with pytest.raises(WebhookVerificationError, match="No matching"):
        verify_webhook(tampered, headers(sign(SECRET, MSG_ID, TS, BODY)), SECRET, now=NOW.timestamp())


@pytest.mark.parametrize("signature", ["v1,é", "v1,✓ v1,abc", "v1,", "v2,é"])
def test_non_ascii_or_malformed_signature_is_a_verification_error(signature: str) -> None:
    with pytest.raises(WebhookVerificationError, match="No matching"):
        verify_webhook(BODY, headers(signature), SECRET, now=NOW.timestamp())


@pytest.mark.parametrize("offset", [-301, 301])
def test_timestamp_outside_tolerance(offset: int) -> None:
    ts = str(int(TS) + offset)
    with pytest.raises(WebhookVerificationError, match="tolerance"):
        verify_webhook(BODY, headers(sign(SECRET, MSG_ID, ts, BODY), ts), SECRET, now=NOW.timestamp())


def test_custom_tolerance_and_malformed_timestamp() -> None:
    ts = str(int(TS) - 600)
    verify_webhook(BODY, headers(sign(SECRET, MSG_ID, ts, BODY), ts), SECRET, tolerance_seconds=900, now=NOW.timestamp())
    with pytest.raises(WebhookVerificationError, match="webhook-timestamp"):
        verify_webhook(BODY, headers(sign(SECRET, MSG_ID, TS, BODY), "1.5e9"), SECRET, now=NOW.timestamp())


def test_rotation() -> None:
    both = f"{sign(SECRET, MSG_ID, TS, BODY)} {sign(OLD_SECRET, MSG_ID, TS, BODY)}"
    verify_webhook(BODY, headers(both), SECRET, now=NOW.timestamp())
    verify_webhook(BODY, headers(both), OLD_SECRET, now=NOW.timestamp())
    old_only = sign(OLD_SECRET, MSG_ID, TS, BODY)
    verify_webhook(BODY, headers(old_only), [SECRET, OLD_SECRET], now=NOW.timestamp())
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY, headers(old_only), SECRET, now=NOW.timestamp())


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_missing_headers(missing: str) -> None:
    h = headers(sign(SECRET, MSG_ID, TS, BODY))
    del h[missing]
    with pytest.raises(AstorieError):
        verify_webhook(BODY, h, SECRET, now=NOW.timestamp())


def test_verifies_official_library_signature() -> None:
    signature = Webhook(SECRET).sign(MSG_ID, NOW, BODY)
    assert verify_webhook(BODY, headers(signature), SECRET, now=NOW.timestamp())["type"] == "job.completed"


def test_official_library_verifies_our_signature() -> None:
    ts = str(int(datetime.now(timezone.utc).timestamp()))
    assert Webhook(SECRET).verify(BODY, headers(sign(SECRET, MSG_ID, ts, BODY), ts))["type"] == "job.completed"

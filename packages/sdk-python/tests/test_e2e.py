"""Image, video, cancel, error and recovery flows over real HTTP.

Targets ``ASTORIE_E2E_BASE_URL`` when set (the /v1 mock, packages/api-mock), otherwise
spawns packages/sdk-fixtures/stub-server.mjs. Prompt tokens follow the api-mock spec, so the same
tests run against either. Skipped when neither is available. The spend_limit_required check
needs an account with no standing limit: start the mock with MOCK_PER_REQUEST_SPEND_LIMIT=none.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import FIXTURES

import astorie_client
from astorie_client import AsyncAstorie, Astorie

IMAGE = "demo/image-v1"
VIDEO = "demo/video-v1"
IMAGE_INPUT = {"prompt": "A red chair on a white background", "size": "1024x1024"}
VIDEO_INPUT = {"prompt": "Waves at night", "duration_seconds": 5, "aspect_ratio": "16:9"}
CEILING = "1.000000"
API_KEY = os.environ.get("ASTORIE_E2E_API_KEY", "test-key-not-real")


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    external = os.environ.get("ASTORIE_E2E_BASE_URL")
    if external:
        yield external
        return
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not found and ASTORIE_E2E_BASE_URL not set")
    proc = subprocess.Popen([node, str(FIXTURES / "stub-server.mjs"), "--port", "0"], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line.startswith("listening on "), line
        yield line.removeprefix("listening on ").strip()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.fixture
def client(base_url: str) -> Iterator[Astorie]:
    with Astorie(api_key=API_KEY, base_url=base_url) as c:
        yield c


def wait_for_status(client: Astorie, job_id: str, status: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while client.get_job(job_id)["status"] != status:
        assert time.monotonic() < deadline, f"job never reached {status}"
        time.sleep(0.02)


def test_smoke_list_models_and_quote(client: Astorie) -> None:
    models = client.list_models()
    assert IMAGE in [m["id"] for m in models["data"]]
    quote = client.quote(IMAGE, IMAGE_INPUT)
    assert quote["object"] == "quote" and quote["max_charge_amount"]
    assert client.get_model(IMAGE)["object"] == "model_capabilities"


def test_capabilities_for_every_enabled_model_id_unknown_is_404(client: Astorie) -> None:
    for model in client.list_models()["data"]:
        if model.get("enabled"):
            assert client.get_model(model["id"])["model"]["id"] == model["id"]
    with pytest.raises(astorie_client.NotFoundError):
        client.get_model("demo/no-such-model")


def test_image_flow(client: Astorie) -> None:
    submission = client.submit(IMAGE, IMAGE_INPUT, max_charge_amount=CEILING)
    assert submission.job["status"] == "queued" and submission.idempotency_key
    job = client.wait(submission.job["id"], timeout=10, poll_interval=0.05)
    assert job["status"] == "succeeded"
    assert job["output"]["assets"][0]["type"] == "image"
    assert job["billing"]["state"] == "settled"


def test_video_flow_with_run(client: Astorie) -> None:
    result = client.run(VIDEO, VIDEO_INPUT, max_charge_amount=CEILING, timeout=20, poll_interval=0.1)
    assert result.job["status"] == "succeeded"
    assert result.job["output"]["assets"][0]["type"] == "video"


def test_quoted_submission(client: Astorie) -> None:
    quote = client.quote(IMAGE, IMAGE_INPUT)
    submission = client.submit(IMAGE, IMAGE_INPUT, quote_id=quote["id"])
    assert submission.job["billing"]["quote_id"] == quote["id"]


def test_cancel_records_intent_then_reads_the_outcome(client: Astorie) -> None:
    submission = client.submit(VIDEO, {**VIDEO_INPUT, "prompt": "never ends __timeout__"}, max_charge_amount=CEILING)
    job_id = submission.job["id"]
    wait_for_status(client, job_id, "running")
    requested = client.cancel(job_id)
    assert requested["status"] == "cancel_requested"
    final = client.wait(job_id, timeout=10, poll_interval=0.05)
    assert final["status"] == "canceled"
    assert client.cancel(job_id)["status"] == "canceled"  # repeated cancel is 200, not an error


def test_cancel_after_success_raises_job_not_cancelable(client: Astorie) -> None:
    result = client.run(IMAGE, IMAGE_INPUT, max_charge_amount=CEILING, timeout=10, poll_interval=0.05)
    with pytest.raises(astorie_client.JobNotCancelableError) as info:
        client.cancel(result.job["id"])
    assert info.value.job_id == result.job["id"]


def test_local_wait_timeout_does_not_cancel(client: Astorie) -> None:
    submission = client.submit(IMAGE, {**IMAGE_INPUT, "prompt": "hang __timeout__"}, max_charge_amount=CEILING)
    job_id = submission.job["id"]
    with pytest.raises(astorie_client.WaitTimeoutError) as info:
        client.wait(job_id, timeout=0.3, poll_interval=0.05)
    assert info.value.job_id == job_id
    assert client.get_job(job_id)["status"] in ("queued", "running")
    client.cancel(job_id)


@pytest.mark.parametrize(("token", "code"), [("__fail__", "generation_failed"), ("__bad__", "invalid_input")])
def test_failed_job_is_a_value_and_is_not_resubmitted(client: Astorie, token: str, code: str) -> None:
    result = client.run(IMAGE, {**IMAGE_INPUT, "prompt": f"boom {token}"}, max_charge_amount=CEILING, timeout=10, poll_interval=0.05)
    assert result.job["status"] == "failed"
    assert result.job["error"]["code"] == code
    jobs = [j for j in client.list_jobs(limit=100)["data"] if j["id"] == result.job["id"]]
    assert len(jobs) == 1


def test_idempotent_replay_and_conflict(client: Astorie) -> None:
    key = f"e2e-{uuid.uuid4()}"
    first = client.submit(IMAGE, IMAGE_INPUT, max_charge_amount=CEILING, idempotency_key=key)
    again = client.submit(IMAGE, IMAGE_INPUT, max_charge_amount=CEILING, idempotency_key=key)
    assert again.job["id"] == first.job["id"]
    assert (first.replayed, again.replayed) == (False, True)
    with pytest.raises(astorie_client.IdempotencyKeyConflictError):
        client.submit(IMAGE, {**IMAGE_INPUT, "prompt": "different"}, max_charge_amount=CEILING, idempotency_key=key)


# The stub has no /v1/files; the api-mock server does, with an image_to_image model taking
# ``images: [{"file_id": ...}]`` (packages/api-mock/src/catalog.mjs).
@pytest.mark.skipif(not os.environ.get("ASTORIE_E2E_BASE_URL"), reason="needs the api-mock server")
def test_upload_an_input_file_and_use_it_in_a_job(client: Astorie, tmp_path: Path) -> None:
    path = tmp_path / "reference.png"
    path.write_bytes(bytes([7]) * 64)
    uploaded = client.upload_file(path, mime_type="image/png")
    file_id = uploaded.file["file_id"]
    assert file_id.startswith("file_")
    # Recovering with the same key: the allocation replays and the write-once 412 is success.
    again = client.upload_file(path, mime_type="image/png", idempotency_key=uploaded.idempotency_key)
    assert (again.replayed, again.file["file_id"]) == (True, file_id)
    inputs = {"operation": "image_to_image", "prompt": "Same chair, in blue", "images": [{"file_id": file_id}]}
    result = client.run("google/nano-banana-2", inputs, max_charge_amount=CEILING, timeout=20, poll_interval=0.05)
    assert result.job["status"] == "succeeded"


def test_queue_full_and_unavailable_are_retryable_rejections(base_url: str) -> None:
    with Astorie(api_key=API_KEY, base_url=base_url, max_retries=0) as c:
        with pytest.raises(astorie_client.RateLimitError) as full:
            c.submit(IMAGE, {**IMAGE_INPUT, "prompt": "busy __queue_full__"}, max_charge_amount=CEILING)
        assert full.value.code == "queue_full" and full.value.retryable is True
        assert full.value.retry_after_seconds == 2 and full.value.idempotency_key
        with pytest.raises(astorie_client.ServerError) as down:
            c.submit(IMAGE, {**IMAGE_INPUT, "prompt": "down __unavailable__"}, max_charge_amount=CEILING)
        assert down.value.code == "service_unavailable" and down.value.retryable is True


def test_rejections_are_typed_and_carry_request_ids(client: Astorie) -> None:
    with pytest.raises(astorie_client.InvalidRequestError) as missing_prompt:
        client.submit(IMAGE, {"size": "1024x1024"}, max_charge_amount=CEILING)
    assert missing_prompt.value.code == "invalid_input" and missing_prompt.value.request_id
    with pytest.raises(astorie_client.InvalidRequestError) as no_ceiling:
        client.submit(IMAGE, IMAGE_INPUT)
    assert no_ceiling.value.code == "spend_limit_required"
    with pytest.raises(astorie_client.PaymentRequiredError) as too_low:
        client.submit(IMAGE, IMAGE_INPUT, max_charge_amount="0.000001")
    assert too_low.value.code == "price_limit_exceeded"
    with pytest.raises(astorie_client.NotFoundError):
        client.get_job("job_does_not_exist")


def test_unauthorized_is_typed(base_url: str) -> None:
    with Astorie(base_url=base_url, auth=lambda: {}) as c:
        with pytest.raises(astorie_client.AuthenticationError):
            c.get_balance()


def test_async_client_end_to_end(base_url: str) -> None:
    async def go() -> None:
        async with AsyncAstorie(api_key=API_KEY, base_url=base_url) as c:
            assert (await c.get_balance())["object"] == "balance"
            image = await c.run(IMAGE, IMAGE_INPUT, max_charge_amount=CEILING, timeout=10, poll_interval=0.05)
            assert image.job["status"] == "succeeded"
            hanging = await c.submit(IMAGE, {**IMAGE_INPUT, "prompt": "hang __timeout__"}, max_charge_amount=CEILING)
            await asyncio.sleep(0.15)
            assert (await c.cancel(hanging.job["id"]))["status"] == "cancel_requested"
            assert (await c.wait(hanging.job["id"], timeout=10, poll_interval=0.05))["status"] == "canceled"

    asyncio.run(go())

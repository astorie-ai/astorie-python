"""Launch-plan acceptance for the SDK tasks, on the models those
tasks name, against the api-mock server (packages/api-mock).

Needs ``ASTORIE_E2E_BASE_URL`` (and ``ASTORIE_E2E_API_KEY``); skipped otherwise, because the local
stub has no launch models, files or account limits. Run it on its own: it fills the account's
active-job slots, so a parallel suite against the same mock would make the queued-cancel check
flaky.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import astorie_client
from astorie_client import Astorie, Job

BASE_URL = os.environ.get("ASTORIE_E2E_BASE_URL")
API_KEY = os.environ.get("ASTORIE_E2E_API_KEY", "test-key-not-real")
IMAGE = "google/nano-banana-2"
VIDEO = "bytedance/seedance-2.0-fast"
IMAGE_INPUT = {"prompt": "A red chair on a white background", "aspect_ratio": "1:1", "resolution": "1K", "output_format": "png"}
VIDEO_INPUT = {"operation": "text_to_video", "prompt": "Waves at night"}
CEILING = "1.000000"
WAIT: dict[str, Any] = {"timeout": 30, "poll_interval": 0.1}
# Smallest valid PNG header bytes; the mock checks size and Content-Type, not pixels.
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x00"

pytestmark = pytest.mark.skipif(not BASE_URL, reason="needs the api-mock server (ASTORIE_E2E_BASE_URL)")


def new_client() -> Astorie:
    return Astorie(api_key=API_KEY, base_url=BASE_URL)


@pytest.fixture
def client() -> Iterator[Astorie]:
    with new_client() as c:
        yield c


def is_png(data: bytes) -> bool:
    return data[:4] == b"\x89PNG"


def is_mp4(data: bytes) -> bool:
    return data[4:8] == b"ftyp"


def wait_for_status(client: Astorie, job_id: str, status: str) -> Job:
    deadline = time.monotonic() + 15
    while True:
        job = client.get_job(job_id)
        if job["status"] == status:
            return job
        assert time.monotonic() < deadline, f"job {job_id} never reached {status} (last {job['status']})"
        time.sleep(0.05)


def test_image_on_nano_banana_2_quote_submit_wait_download(client: Astorie, tmp_path: Path) -> None:
    """Image: quote, submit, wait, result URL, download."""
    assert client.quote(IMAGE, IMAGE_INPUT)["max_charge_amount"]
    job = client.run(IMAGE, IMAGE_INPUT, max_charge_amount=CEILING, **WAIT).job
    assert job["status"] == "succeeded"
    asset = job["output"]["assets"][0]
    print(f"image result URL: {asset.get('url')}")
    target = tmp_path / "image.png"
    assert is_png(client.download_asset(asset, path=target))
    assert is_png(target.read_bytes())


def test_video_with_an_uploaded_input_on_seedance_downloaded(client: Astorie, tmp_path: Path) -> None:
    """Upload an owned input, use it, poll, download."""
    first_frame = tmp_path / "first-frame.png"
    first_frame.write_bytes(PNG)
    file_id = client.upload_file(first_frame, mime_type="image/png").file["file_id"]
    inputs = {"operation": "image_to_video", "prompt": "The chair turns slowly", "images": [{"file_id": file_id}]}
    job = client.run(VIDEO, inputs, max_charge_amount=CEILING, **WAIT).job
    assert job["status"] == "succeeded"
    print(f"video result URL: {job['output']['assets'][0].get('url')}")
    assert is_mp4(client.download_asset(job["output"]["assets"][0]))


def test_cancel_while_queued_is_canceled_and_released(client: Astorie) -> None:
    slots = int(client.get_account().get("limits", {}).get("max_active_jobs", 2))
    blockers = [
        client.submit(VIDEO, {**VIDEO_INPUT, "prompt": "hold a slot __timeout__"}, max_charge_amount=CEILING).job
        for _ in range(slots)
    ]
    try:
        job = client.submit(VIDEO, VIDEO_INPUT, max_charge_amount=CEILING).job
        assert (job["status"], job.get("wait_reason")) == ("queued", "account_capacity")
        client.cancel(job["id"])
        final = client.wait(job["id"], **WAIT)
        assert final["status"] == "canceled"
        assert (final["billing"]["state"], final["billing"]["charged_amount"]) == ("released", "0.000000")
    finally:
        for blocker in blockers:
            client.cancel(blocker["id"])
            client.wait(blocker["id"], **WAIT)


def test_cancel_while_running_reports_the_server_outcome(client: Astorie) -> None:
    job = client.submit(VIDEO, {**VIDEO_INPUT, "prompt": "runs until cancelled __timeout__"}, max_charge_amount=CEILING).job
    wait_for_status(client, job["id"], "running")
    assert client.cancel(job["id"])["status"] == "cancel_requested"
    final = client.wait(job["id"], **WAIT)
    assert final["status"] == "canceled"
    assert final["billing"]["state"] != "reserved"


def test_cancel_after_success_is_too_late_and_keeps_the_result(client: Astorie) -> None:
    job = client.run(IMAGE, IMAGE_INPUT, max_charge_amount=CEILING, **WAIT).job
    with pytest.raises(astorie_client.JobNotCancelableError):
        client.cancel(job["id"])
    after = client.get_job(job["id"])
    assert (after["status"], after["output"]["availability"]) == ("succeeded", "available")
    assert is_png(client.download_asset(after["output"]["assets"][0]))


def test_local_timeout_then_a_second_client_resumes_by_job_id(client: Astorie) -> None:
    submission = client.submit(VIDEO, VIDEO_INPUT, max_charge_amount=CEILING)
    job_id = submission.job["id"]
    with pytest.raises(astorie_client.WaitTimeoutError) as info:
        client.wait(job_id, timeout=0.2, poll_interval=0.05)
    assert info.value.job_id == job_id
    with new_client() as second:
        resumed = second.wait(job_id, **WAIT)
        assert (resumed["id"], resumed["status"]) == (job_id, "succeeded")
        # The same key still names the same job: resuming never bought a second one.
        replay = second.submit(VIDEO, VIDEO_INPUT, max_charge_amount=CEILING, idempotency_key=submission.idempotency_key)
        assert (replay.replayed, replay.job["id"]) == (True, job_id)

"""The real-API smoke script's file probe stays bounded: every run reuses one allocation."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPT = PACKAGE / "scripts" / "real_api_smoke.py"
MOCK = PACKAGE.parent / "api-mock" / "src" / "server.mjs"


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    node = shutil.which("node")
    if node is None or not MOCK.exists():
        pytest.skip("needs node and packages/api-mock")
    port = str(random.randint(20_000, 40_000))
    env = {**os.environ, "PORT": port, "MOCK_STEP_MS": "20", "MOCK_BALANCE": "100.000000", "MOCK_PER_REQUEST_SPEND_LIMIT": "none"}
    proc = subprocess.Popen([node, str(MOCK)], env=env, stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    deadline = time.monotonic() + 10
    while "listening" not in proc.stdout.readline():
        assert time.monotonic() < deadline, "mock did not start"
    yield f"http://127.0.0.1:{port}"
    proc.terminate()
    proc.wait()


def smoke(base_url: str) -> str:
    env = {
        **os.environ,
        "ASTORIE_BASE_URL": base_url,
        "ASTORIE_API_KEY": "sk_test_mock",
        "ASTORIE_SMOKE_IMAGE_MODEL": "demo/image-v1",
        "ASTORIE_SMOKE_IMAGE_INPUT": json.dumps({"prompt": "A red chair", "size": "1024x1024"}),
        "ASTORIE_SMOKE_VIDEO_MODEL": "demo/video-v1",
        "ASTORIE_SMOKE_VIDEO_INPUT": json.dumps({"prompt": "Waves at night", "duration_seconds": 5, "aspect_ratio": "16:9"}),
        "ASTORIE_SMOKE_MAX_CHARGE": "1.000000",
    }
    run = subprocess.run([sys.executable, str(SCRIPT), "--yes"], env=env, capture_output=True, text=True, timeout=120)
    return next((line for line in run.stdout.splitlines() if "file allocation" in line), "")


def test_two_runs_share_one_probe_allocation(base_url: str) -> None:
    first, second = smoke(base_url), smoke(base_url)
    ids = [re.search(r"PASS .* (file_[\w-]+)", line) for line in (first, second)]
    assert ids[0] is not None, first
    assert ids[1] is not None, second
    assert ids[0].group(1) == ids[1].group(1)
    assert "(replayed)" in second

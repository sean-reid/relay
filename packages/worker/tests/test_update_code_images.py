"""relay-update-code and the release's own relay-worker, tested together against a fake docker."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "infra/worker/tests/test_update_code_images.sh"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is needed to build the fixture")
def test_the_update_script_and_the_worker_free_the_cache_together() -> None:
    done = subprocess.run(
        ["bash", str(SCRIPT)],
        env={**os.environ, "RELAY_TEST_PYTHON": sys.executable, "RELAY_REQUIRE_REAL_WORKER": "1"},
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-2000:]
    assert "FAIL" not in done.stdout

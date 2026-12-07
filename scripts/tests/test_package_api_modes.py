"""The API zip does not depend on the umask of whoever builds it.

Lambda unpacks the zip as another user, so every entry must be readable by others, and the
script promises the same bytes for the same sources. RELAY_REQUIRE_ZIP=1 turns a missing uv
into a failure.
"""

import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "package-api.sh"
ZIP = ROOT / "dist" / "relay-api.zip"


def build(umask: int) -> bytes:
    previous = os.umask(umask)
    try:
        subprocess.run([str(SCRIPT)], cwd=ROOT, check=True, capture_output=True, text=True)
    finally:
        os.umask(previous)
    return ZIP.read_bytes()


def test_the_zip_is_readable_by_others_and_identical_under_a_private_umask() -> None:
    if shutil.which("uv") is None or shutil.which("zip") is None:
        if os.environ.get("RELAY_REQUIRE_ZIP") == "1":
            pytest.fail("uv and zip are needed to build the API package")
        pytest.skip("uv and zip are not installed")
    open_umask = build(0o022)
    private_umask = build(0o077)
    assert private_umask == open_umask
    ZIP.write_bytes(private_umask)
    with zipfile.ZipFile(ZIP) as archive:
        modes = {info.filename: (info.external_attr >> 16) & 0o777 for info in archive.infolist()}
    assert modes
    unreadable = [name for name, mode in modes.items() if not mode & 0o004]
    assert unreadable == []
    assert {mode & 0o777 for mode in modes.values()} <= {0o644, 0o755}

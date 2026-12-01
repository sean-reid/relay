"""The zip scripts/package-api.sh builds holds the notify handler and what it imports.

The zip's compiled files are for Lambda's arm64 Python, so the handler cannot be imported from it
here. The modules a fresh interpreter loads for the handler are checked against the zip instead.
RELAY_REQUIRE_ZIP=1 turns a missing zip into a failure.
"""

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ZIP = ROOT / "dist" / "relay-api.zip"
# Imports that botocore and urllib3 try and survive without; a development environment has them.
OPTIONAL = {"backports", "certifi", "cython_runtime"}
LISTING = (
    "import sys\n"
    "import relay_notify.handler\n"
    "names = {m.split('.')[0] for m in sys.modules}\n"
    "print('\\n'.join(sorted(names - set(sys.stdlib_module_names) - set(sys.builtin_module_names))))\n"
)


@pytest.fixture(scope="module")
def names() -> set[str]:
    if not ZIP.is_file():
        if os.environ.get("RELAY_REQUIRE_ZIP") == "1":
            pytest.fail(f"{ZIP} is missing; run scripts/package-api.sh")
        pytest.skip(f"{ZIP} is missing; run scripts/package-api.sh")
    with zipfile.ZipFile(ZIP) as archive:
        return {entry.split("/")[0].split(".")[0] for entry in archive.namelist()}


def test_the_zip_holds_the_notify_handler_beside_the_api_handler() -> None:
    if not ZIP.is_file():
        pytest.skip(f"{ZIP} is missing; run scripts/package-api.sh")
    with zipfile.ZipFile(ZIP) as archive:
        listed = archive.namelist()
    assert "relay_notify/handler.py" in listed
    assert "relay_api/handler.py" in listed


def test_the_zip_holds_every_module_the_notify_handler_imports(names: set[str]) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c", LISTING], capture_output=True, text=True, check=True
    )
    needed = {name for name in done.stdout.split() if name != "__main__"}
    assert {"relay_notify", "relay_domain", "boto3"} <= needed
    missing = sorted(name for name in needed - names - OPTIONAL if not name.startswith("_"))
    assert not missing, missing

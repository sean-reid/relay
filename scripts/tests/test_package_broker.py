import os
import platform
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "package-broker.sh"
HOSTS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
}
IMPORT = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "import relay_broker.handler as h, cryptography, relay_publish, relay_store, relay_domain; "
    "print(h.handle.__module__); "
    "print(*(m.__file__ for m in (h, cryptography, relay_publish, relay_store, relay_domain)), sep='\\n')"
)


def build(dist: Path) -> Path:
    host = HOSTS.get((platform.system(), platform.machine()))
    if host is None:
        pytest.skip("no uv platform name for this machine")
    env = os.environ | {
        "RELAY_PACKAGE_DIST": str(dist),
        "RELAY_PACKAGE_PLATFORM": host,
        "RELAY_PACKAGE_PYTHON": f"{sys.version_info.major}.{sys.version_info.minor}",
    }
    done = subprocess.run(
        [str(SCRIPT)], env=env, capture_output=True, text=True, check=False, timeout=600
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return dist / "relay-broker.zip"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build(tmp_path_factory.mktemp("broker-zip"))


def test_the_zip_imports_the_handler_with_only_its_contents_on_the_path(
    built: Path, tmp_path: Path
) -> None:
    unpacked = tmp_path / "unpacked"
    with zipfile.ZipFile(built) as archive:
        archive.extractall(unpacked)
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-c", IMPORT, str(unpacked)],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    module, *files = done.stdout.split()
    assert module == "relay_broker.handler"
    assert len(files) == 5
    for file in files:
        assert file.startswith(str(unpacked))


def test_the_zip_carries_the_signing_code_and_none_of_the_api(built: Path) -> None:
    with zipfile.ZipFile(built) as archive:
        top = {name.split("/")[0] for name in archive.namelist()}
    assert {"relay_broker", "relay_publish", "relay_store", "relay_domain", "cryptography"} <= top
    assert not {"relay_api", "relay_controller", "relay_worker", "relay_cli", "fastapi"} & top


def test_the_same_sources_make_the_same_zip(built: Path) -> None:
    first = built.read_bytes()
    assert build(built.parent).read_bytes() == first


def test_the_size_limit_is_the_apis() -> None:
    assert "limit=$((45 * 1024 * 1024))" in SCRIPT.read_text("utf-8")
    assert "limit=$((45 * 1024 * 1024))" in (ROOT / "scripts" / "package-api.sh").read_text("utf-8")

"""The zip scripts/package-api.sh builds holds the lifecycle handler and what it imports.

The handler is imported from the unpacked zip in an interpreter with no site packages. The zip's
compiled files are for Lambda's Linux arm64 Python 3.13 and cannot load anywhere else, and the
domain models need pydantic's compiled core to build at import, so a stand-in will not do. The
zip's own `pydantic_core` and `yaml/_yaml` are therefore removed, and the host's `pydantic_core`
(the same pinned version, checked) is linked in its place. Every other module the handler
imports, boto3 and botocore included, must come from the zip, so a pure Python module missing
from it, or a syntax error in it, fails here. What this does not prove is that the compiled
modules load on Lambda; the API's health check after a deploy proves that for the shared ones.
RELAY_REQUIRE_ZIP=1 turns a missing zip into a failure.
"""

import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[2]
ZIP = ROOT / "dist" / "relay-api.zip"
# Imports that botocore and urllib3 try and survive without; a development environment has them.
OPTIONAL = {"backports", "certifi", "cython_runtime"}
LISTING = (
    "import sys\n"
    "import relay_lifecycle.handler\n"
    "names = {m.split('.')[0] for m in sys.modules}\n"
    "print('\\n'.join(sorted(names - set(sys.stdlib_module_names) - set(sys.builtin_module_names))))\n"
)


BRIDGED = {"pydantic_core"}
UNNEEDED = {"yaml"}
LOADING = (
    "import json, sys, sysconfig\n"
    "root, bridge = sys.argv[1:3]\n"
    "sys.path[:0] = [root, bridge]\n"
    "import relay_lifecycle.handler as loaded\n"
    "stdlib = tuple(sysconfig.get_paths()[k] for k in ('stdlib', 'platstdlib'))\n"
    "foreign = sorted(\n"
    "    {name.split('.')[0] for name, module in sys.modules.items()\n"
    "     if (path := getattr(module, '__file__', None))\n"
    "     and not path.startswith((root, bridge) + stdlib)}\n"
    ")\n"
    "print(json.dumps({'callable': callable(loaded.handle), 'foreign': foreign,\n"
    "                  'core': sys.modules['pydantic_core'].__file__}))\n"
)


def require_zip() -> None:
    if ZIP.is_file():
        return
    message = f"{ZIP} is missing; run scripts/package-api.sh"
    if os.environ.get("RELAY_REQUIRE_ZIP") == "1":
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture(scope="module")
def names() -> set[str]:
    require_zip()
    with zipfile.ZipFile(ZIP) as archive:
        return {entry.split("/")[0].split(".")[0] for entry in archive.namelist()}


class Unpacked(NamedTuple):
    root: Path
    bridge: Path
    compiled: set[str]


def version_in_zip(root: Path, name: str) -> str:
    (info,) = root.glob(f"{name}-*.dist-info")
    return info.name.removeprefix(f"{name}-").removesuffix(".dist-info")


@pytest.fixture(scope="module")
def unpacked(tmp_path_factory: pytest.TempPathFactory) -> Unpacked:
    require_zip()
    root = tmp_path_factory.mktemp("relay-api-zip")
    with zipfile.ZipFile(ZIP) as archive:
        archive.extractall(root)
    compiled = {path.relative_to(root).parts[0] for path in root.rglob("*.so")}
    unexpected = compiled - BRIDGED - UNNEEDED
    assert not unexpected, f"the zip holds compiled modules this test does not cover: {unexpected}"
    for path in root.rglob("*.so"):
        path.unlink()
    shutil.rmtree(root / "pydantic_core")
    host = importlib.util.find_spec("pydantic_core")
    if host is None or host.origin is None:
        pytest.skip("pydantic_core is not installed on this machine")
    pinned = version_in_zip(root, "pydantic_core")
    assert importlib.metadata.version("pydantic_core") == pinned, "host and zip differ"
    bridge = tmp_path_factory.mktemp("relay-api-host")
    (bridge / "pydantic_core").symlink_to(Path(host.origin).parent)
    return Unpacked(root, bridge, compiled)


def test_the_zip_holds_the_lifecycle_handler() -> None:
    require_zip()
    with zipfile.ZipFile(ZIP) as archive:
        assert "relay_lifecycle/handler.py" in archive.namelist()
        assert "relay_api/handler.py" in archive.namelist()


def test_the_lifecycle_handler_loads_from_the_zip_with_only_the_compiled_core_from_the_host(
    unpacked: Unpacked,
) -> None:
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            LOADING,
            str(unpacked.root),
            str(unpacked.bridge),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    result = json.loads(done.stdout)
    assert result["callable"] is True
    assert result["foreign"] == []
    assert result["core"].startswith(str(unpacked.bridge))


def test_the_zip_holds_every_module_the_handler_imports(names: set[str]) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c", LISTING], capture_output=True, text=True, check=True
    )
    needed = {name for name in done.stdout.split() if name != "__main__"}
    assert "relay_lifecycle" in needed
    assert "boto3" in needed
    absent = needed - names - OPTIONAL
    missing = sorted(name for name in absent if not name.startswith("_"))
    assert not missing, missing

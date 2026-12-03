"""The zip scripts/package-api.sh builds holds the lifecycle handler and what it imports.

The handler is imported from the unpacked zip alone, in an interpreter with no site packages. The
zip's compiled files are for Lambda's Linux arm64 Python 3.13, so on any other machine the import
must stop at one of those compiled modules and nowhere else; the pure Python it needs is then
checked against the zip by name. The deploy proves the load on Lambda itself. RELAY_REQUIRE_ZIP=1
turns a missing zip into a failure.
"""

import json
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
    "import relay_lifecycle.handler\n"
    "names = {m.split('.')[0] for m in sys.modules}\n"
    "print('\\n'.join(sorted(names - set(sys.stdlib_module_names) - set(sys.builtin_module_names))))\n"
)


LOADING = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "try:\n"
    "    import relay_lifecycle.handler as loaded\n"
    "except ImportError as error:\n"
    "    print(json.dumps({'loaded': False, 'name': error.name, 'error': str(error)}))\n"
    "else:\n"
    "    print(json.dumps({'loaded': True, 'callable': callable(loaded.handle)}))\n"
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


@pytest.fixture(scope="module")
def unpacked(tmp_path_factory: pytest.TempPathFactory) -> Path:
    require_zip()
    target = tmp_path_factory.mktemp("relay-api-zip")
    with zipfile.ZipFile(ZIP) as archive:
        archive.extractall(target)
    return target


def compiled_modules(root: Path) -> set[str]:
    """Dotted names of the extension modules in the unpacked zip."""
    return {
        ".".join((*path.relative_to(root).parts[:-1], path.name.split(".")[0]))
        for path in root.rglob("*.so")
    }


def test_the_zip_holds_the_lifecycle_handler() -> None:
    require_zip()
    with zipfile.ZipFile(ZIP) as archive:
        assert "relay_lifecycle/handler.py" in archive.namelist()
        assert "relay_api/handler.py" in archive.namelist()


def test_the_lifecycle_handler_loads_from_the_zip_alone_or_stops_at_a_compiled_module(
    unpacked: Path,
) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-c", LOADING, str(unpacked)],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(done.stdout)
    if result["loaded"]:
        assert result["callable"] is True
        return
    compiled = compiled_modules(unpacked)
    assert compiled, "the zip holds no compiled module, so nothing explains the failed import"
    assert result["name"] in compiled, result["error"]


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

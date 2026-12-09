"""Python: a uv.lock, or a requirements.txt with a hash on every entry, installed from wheels."""

import hashlib
import re
import struct
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NoReturn

from relay_controller.deps_python_list import HASH, canonical, parse
from relay_controller.deps_python_lock import FILES_HOST, PYTHON_VERSION
from relay_controller.deps_python_lock import read as read_lock
from relay_controller.deps_types import (
    Chosen,
    DependencyError,
    DependencyOutageError,
    Ecosystem,
    FetchContext,
    Resolved,
    Step,
)
from relay_controller.dockerio import IMAGES

__all__ = ["PYTHON", "PYTHON_VERSION", "VENV", "canonical", "parse"]

VENV = "/opt/relay-venv"
MAX_FILE_BYTES = 5 << 20
MAX_UNPACKED = 3 << 29
MAX_ENTRIES = 150_000
MAX_WHEEL_ENTRIES = 0xFFFE
FALLBACK = IMAGES / "python" / "pytest-requirements.txt"
OPTIONAL = ("requirements.txt", "pyproject.toml")

EXPORT = (
    "uv",
    "export",
    "--frozen",
    "--offline",
    "--no-emit-project",
    "--no-emit-workspace",
    "--no-header",
    "--no-annotate",
    "--format",
    "requirements-txt",
    "--project",
    "/relay/in",
    "--output-file",
    "/relay/out/requirements.txt",
)
EXPORT_ENV = {
    "UV_CACHE_DIR": "/tmp/uv-cache",
    "UV_NO_CONFIG": "1",
    "UV_NO_PROGRESS": "1",
    "UV_PYTHON_DOWNLOADS": "never",
    "UV_OFFLINE": "1",
}
FETCH = (
    "pip",
    "download",
    "--only-binary",
    ":all:",
    "--require-hashes",
    "--no-deps",
    "--no-cache-dir",
    "--disable-pip-version-check",
    "--no-input",
    "--progress-bar",
    "off",
    "--retries",
    "2",
    "--timeout",
    "30",
    "-r",
    "/relay/in/requirements.txt",
    "-d",
    "/relay/fetched",
)
INSTALL = (
    f"set -e; python -m venv --without-pip {VENV}; pip --python {VENV}/bin/python install "
    "--no-index --find-links /relay/fetched --find-links /opt/relay/wheels --require-hashes "
    "--only-binary :all: --no-cache-dir --disable-pip-version-check --no-input "
    "-r /relay/in/requirements.txt"
)


def choose(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> Chosen | None:
    """The lock to use: uv.lock with pyproject.toml, else a requirements.txt that is a valid hashed
    list, else nothing. A requirements.txt or pyproject.toml that is missing, unreadable or too
    large counts as absent unless the uv.lock needs it; the uv.lock is strict."""
    if "uv.lock" in files:
        for name in ("uv.lock", "pyproject.toml"):
            if len(files.get(name, b"")) > MAX_FILE_BYTES:
                raise DependencyError(f"{name} is over {MAX_FILE_BYTES >> 20} MiB")
        if "pyproject.toml" not in files:
            raise DependencyError(
                "uv.lock is committed without a usable pyproject.toml, which has to be a regular "
                f"file under {MAX_FILE_BYTES >> 20} MiB"
            )
        read_lock(files["uv.lock"])
        step = Step(
            EXPORT,
            {"uv.lock": files["uv.lock"], "pyproject.toml": files["pyproject.toml"]},
            EXPORT_ENV,
        )
        return Chosen("uv", export=step, lock=files["uv.lock"])
    raw = files.get("requirements.txt", b"")
    text = raw.decode("utf-8", errors="replace") if len(raw) <= MAX_FILE_BYTES else ""
    if "--hash=" not in text:
        return None
    try:
        parse(text)
    except DependencyError:
        return None
    return Chosen("requirements", text=text)


def why_not(files: Mapping[str, bytes]) -> str:
    """One line on why a requirements.txt that has hashes is not installed, or nothing."""
    raw = files.get("requirements.txt", b"")
    if "uv.lock" in files or b"--hash=" not in raw[: MAX_FILE_BYTES + 1]:
        return ""
    if len(raw) > MAX_FILE_BYTES:
        return f"requirements.txt is over {MAX_FILE_BYTES >> 20} MiB"
    try:
        parse(raw.decode("utf-8", errors="replace"))
    except DependencyError as error:
        return f"requirements.txt is not used, so its packages are not installed: {error}"
    return ""


def resolve(chosen: Chosen, text: str) -> Resolved:
    """The checked list. For a uv.lock, each package must have a wheel in the lock."""
    found = parse(text)
    if chosen.lock is not None:
        locked = read_lock(chosen.lock)
        for line in found.text.splitlines():
            head, _, rest = line.partition("==")
            key = f"{head.split('[')[0]}=={rest.split()[0]}"
            package = locked.get(key)
            if package is not None and not package.get("wheels"):
                raise DependencyError(
                    f"{key.replace('==', ' ')} has only a source distribution in the lock; "
                    "relay installs wheels only"
                )
    return found


def fallback_text(resolved: Resolved) -> str:
    """The lock's list, with the image's pytest and what it needs added for each name the lock
    does not have, so `pytest` always runs."""
    extra = [
        line
        for line in parse(FALLBACK.read_text(encoding="utf-8")).text.splitlines()
        if canonical(line.split("==")[0].split("[")[0]) not in resolved.names
    ]
    if "pytest" in resolved.names:
        return resolved.text
    return resolved.text + "".join(f"{line}\n" for line in extra)


OUTAGE = re.compile(
    r"Connection(?:Error| refused| reset| aborted)|Max retries exceeded|Read timed out|"
    r"Temporary failure in name resolution|Name or service not known|ProxyError|"
    r"Network is unreachable|RemoteDisconnected|"
    r"\b5\d\d (?:Server Error|Bad Gateway|Service Unavailable|Gateway Time-?out)|"
    r"HTTP error 5\d\d",
    re.IGNORECASE,
)
MISMATCH = re.compile(r"DO NOT MATCH THE HASHES")
MISMATCHED = re.compile(r"^\s+(\S+==\S+) from ", re.MULTILINE)
NO_WHEEL = re.compile(r"No matching distribution found for (\S+)")
NEEDS = re.compile(r"Requires-Python|requires a different Python|python_requires", re.IGNORECASE)
CONFLICT = re.compile(r"ResolutionImpossible|conflict|incompatible", re.IGNORECASE)
UNPINNED = re.compile(r"Hashes are required|must have their versions pinned|not pinned")
INDEX_URL = "https://pypi.org/simple"
PAGE = (
    "import os, ssl, sys, urllib.error, urllib.request as r\n"
    "context = ssl.create_default_context(cafile=os.environ.get('PIP_CERT'))\n"
    "try:\n"
    "    print(r.urlopen(sys.argv[1], timeout=30, context=context).status)\n"
    "except urllib.error.HTTPError as error:\n"
    "    print(error.code)\n"
    "except Exception:\n"
    "    print(0)\n"
)


def _tail(text: str, lines: int = 6) -> str:
    kept = [line.strip() for line in text.strip().splitlines() if line.strip()][-lines:]
    return " | ".join(kept)


def _sha256(path: Path) -> str:
    found = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            found.update(chunk)
    return found.hexdigest()


def _entries(path: Path) -> int:
    """The entry count in the end-of-central-directory record of a zip, read from its last bytes
    and before the archive is opened; 0xFFFF and more are refused."""
    with path.open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        handle.seek(max(size - 65_557, 0))
        tail = handle.read()
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) < at + 22:
        raise DependencyError(f"{path.name} is not a valid wheel")
    (count,) = struct.unpack("<H", tail[at + 10 : at + 12])
    if count > MAX_WHEEL_ENTRIES or tail.rfind(b"PK\x06\x07") >= 0:
        raise DependencyError(f"{path.name} holds more than {MAX_WHEEL_ENTRIES} entries")
    return int(count)


def _declared(wheels: list[Path]) -> None:
    """Refuse the download when the sizes and entry counts its wheels declare, summed, pass what
    an install may unpack. Only central directories are read."""
    total, entries, sizes = 0, 0, []
    for path in wheels:
        entries += _entries(path)
        try:
            with zipfile.ZipFile(path) as archive:
                size = sum(item.file_size for item in archive.infolist())
        except (zipfile.BadZipFile, OSError, ValueError) as error:
            raise DependencyError(f"{path.name} is not a valid wheel") from error
        sizes.append((size, path.name))
        total += size
        if total > MAX_UNPACKED or entries > MAX_ENTRIES:
            largest = ", ".join(f"{name} ({n / 1e6:.0f} MB)" for n, name in sorted(sizes)[::-1][:3])
            raise DependencyError(
                f"the wheels unpack to over {MAX_UNPACKED >> 20} MiB or {MAX_ENTRIES} files "
                f"(so far {total / 1e6:.0f} MB in {entries} entries); the largest are {largest}"
            )


def verify(resolved: Resolved, fetched: Path) -> int:
    """Check every wheel in `fetched` against a hash of the list, here on the host, and the sizes
    the wheels declare against the limits of an install, before anything is unpacked. Returns how
    many wheels came."""
    allowed = set(HASH.findall(resolved.text))
    found = sorted(fetched.rglob("*"))
    for path in found:
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise DependencyError(f"{path.name} is not a plain file")
    wheels = [path for path in found if path.is_file()]
    for path in wheels:
        if path.parent != fetched or not path.name.endswith(".whl"):
            raise DependencyError(f"{path.relative_to(fetched)} is not a wheel in the download")
        if _sha256(path) not in allowed:
            raise DependencyError(f"{path.name} does not match any hash in the lock")
    _declared(wheels)
    return len(wheels)


def fetch_failed(text: str, context: FetchContext) -> NoReturn:
    """Read pip's output: which package, and whether the author or the network is at fault."""
    where = f" for {context.platform}" if context.platform else ""
    if context.refused:
        raise DependencyError(
            f"a download was refused: {context.refused[0]} is not one of {', '.join(context.hosts)}"
        )
    if MISMATCH.search(text):
        names = ", ".join(dict.fromkeys(MISMATCHED.findall(text))) or "a package"
        raise DependencyError(f"the download does not match the hash in the lock: {names}")
    found = NO_WHEEL.search(text)
    if NEEDS.search(text) and found:
        raise DependencyError(f"{found.group(1)} needs another Python version")
    if OUTAGE.search(text):
        raise DependencyOutageError(
            f"the registry could not be reached: {_tail(text)}", network=True
        )
    if found is not None:
        name = found.group(1)
        url = context.env.get("PIP_INDEX_URL", INDEX_URL).rstrip("/")
        answered = context.probe(Step(("python", "-c", PAGE, f"{url}/{name.split('==')[0]}/")))
        status = int(answered.strip().splitlines()[-1]) if answered.strip() else 0
        if status == 404:
            raise DependencyError(f"{name} is not on the registry")
        if status != 200:
            raise DependencyOutageError(
                f"the registry answered {status or 'nothing'}", network=True
            )
        raise DependencyError(f"{name} has no wheel{where}; relay installs wheels only")
    raise DependencyError(f"the fetch failed: {_tail(text)}")


def install_failed(text: str) -> NoReturn:
    if UNPINNED.search(text):
        raise DependencyError(f"the lock does not cover everything a package needs: {_tail(text)}")
    if CONFLICT.search(text):
        raise DependencyError(
            "the packages conflict, or conflict with the pytest relay adds when the lock "
            f"has none: {_tail(text)}"
        )
    raise DependencyError(f"the install failed: {_tail(text)}")


def oversize(fetched: Path, total: int) -> str:
    found = sorted(((p.stat().st_size, p.name) for p in fetched.glob("*.whl")), reverse=True)
    largest = ", ".join(f"{name} ({size / 1e6:.0f} MB)" for size, name in found[:3])
    return f"the largest are {largest}"


def fetch(resolved: Resolved) -> Step:
    return Step(FETCH, {"requirements.txt": resolved.text.encode()})


def install(resolved: Resolved) -> Step:
    return Step(("sh", "-c", INSTALL), {"requirements.txt": fallback_text(resolved).encode()})


NOTE = (
    "You have Python 3.12 and the {count} packages the committed lock lists, in a virtual "
    "environment that comes first on PATH. From a uv.lock these are the project's dependencies "
    "and its default dependency groups (dev, unless pyproject.toml says otherwise), and no extra "
    "and no other group; from a requirements.txt, every entry. python, pytest and the "
    "programs the packages install are the project's. When the lock has no pytest, relay's "
    "pytest 9.2.0 is in it. They were installed before your attempt from the lock at the commit "
    "this run started from, from wheels, with no package code run. You cannot add or change "
    "packages: changing uv.lock, requirements.txt or pyproject.toml in the tree changes "
    "nothing installed. The project itself is not installed, so run python -m pytest from the "
    "tree root or set pythonpath in the pytest configuration. There is no compiler, make, git or "
    "pandoc on PATH. There is no network, and nothing can be installed or fetched. The root "
    "filesystem and the virtual environment are read-only. You can write in the tree, where "
    "your task allows, and in /tmp (512 MB) and /home/sandbox (256 MB), which start empty and "
    "are discarded when the attempt ends. Memory, counting what you put in /tmp and home, is "
    "limited to 2 GB. The tree has no .git."
)

PYTHON = Ecosystem(
    name="python",
    environments=frozenset({"shell@project"}),
    reads=("uv.lock", "pyproject.toml", "requirements.txt"),
    hosts=("pypi.org", FILES_HOST),
    mount=VENV,
    path_dirs=("bin",),
    variables={"VIRTUAL_ENV": VENV},
    choose=choose,
    resolve=resolve,
    fetch=fetch,
    install=install,
    verify=verify,
    fetch_failed=fetch_failed,
    install_failed=install_failed,
    oversize=oversize,
    note=NOTE,
    optional=OPTIONAL,
    why_not=why_not,
)

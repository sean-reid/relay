"""Python: a uv.lock, or a requirements.txt with a hash on every entry, installed from wheels."""

import hashlib
import re
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NoReturn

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

PYTHON_VERSION = (3, 12)
VENV = "/opt/relay-venv"
INDEX = "https://pypi.org/simple"
FILES_HOST = "files.pythonhosted.org"
MAX_FILE_BYTES = 5 << 20
MAX_PACKAGES = 1500
FALLBACK = IMAGES / "python" / "pytest-requirements.txt"

PIN = re.compile(
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?P<extras>\[[A-Za-z0-9._,-]*\])?"
    r"==(?P<version>[A-Za-z0-9._!+*-]+)"
    r"(?:\s*;\s*(?P<marker>[^#]*?))?"
    r"(?P<hashes>(?:\s+--hash=sha256:[0-9a-f]{64})+)"
)
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
CLAUSE = re.compile(r"\s*(>=|<=|==|!=|~=|>|<)\s*(\d+(?:\.\d+)*)(\.\*)?\s*")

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


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _refuse_line(line: str, number: int) -> str:
    word = line.split()[0] if line.split() else line
    if word.startswith("-"):
        return f"line {number}: the option {word.split('=')[0]} is not allowed"
    if "@" in line or "://" in line or word.startswith(("git+", ".", "/", "~")):
        return f"line {number}: {word} is a URL, a git source or a path, not a pinned release"
    if "==" not in word and "==" not in line:
        return f"line {number}: {word} is not pinned with =="
    if "--hash=sha256:" not in line:
        return f"line {number}: {word} has no sha256 hash"
    return f"line {number}: {word} is not a pinned requirement with sha256 hashes"


def _logical(text: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    pending, started = "", 0
    for number, raw in enumerate(text.splitlines(), 1):
        piece = raw.split(" #")[0] if not raw.lstrip().startswith("#") else ""
        if not pending:
            started = number
        if piece.rstrip().endswith("\\"):
            pending += piece.rstrip()[:-1] + " "
            continue
        pending += piece
        if pending.strip():
            lines.append((started, " ".join(pending.split())))
        pending = ""
    if pending.strip():
        lines.append((started, " ".join(pending.split())))
    return lines


def parse(text: str) -> Resolved:
    """The list `text` holds, once every line is a pinned release with a sha256 hash and nothing
    else: no option, URL, git source or path. The result is sorted, so the same set of
    requirements always has the same digest."""
    entries: list[str] = []
    names: set[str] = set()
    for number, line in _logical(text):
        found = PIN.fullmatch(line)
        if found is None:
            raise DependencyError(_refuse_line(line, number))
        name = canonical(found["name"])
        hashes = sorted(set(HASH.findall(found["hashes"])))
        marker = f" ; {found['marker']}" if found["marker"] else ""
        entries.append(
            f"{name}{found['extras'] or ''}=={found['version']}{marker} "
            + " ".join(f"--hash=sha256:{h}" for h in hashes)
        )
        names.add(name)
    if len(entries) > MAX_PACKAGES:
        raise DependencyError(f"the list has {len(entries)} entries; the limit is {MAX_PACKAGES}")
    body = "\n".join(sorted(entries)) + ("\n" if entries else "")
    return Resolved(body, frozenset(names), hashlib.sha256(body.encode()).hexdigest())


def _allows(spec: str, version: tuple[int, ...]) -> bool:
    for clause in spec.split(","):
        found = CLAUSE.fullmatch(clause)
        if found is None:
            return True
        op, number, star = found.groups()
        want = tuple(int(part) for part in number.split("."))
        have = version[: len(want)]
        ok = {
            ">=": version >= want,
            "<=": have <= want,
            ">": version > want and have != want,
            "<": have < want,
            "==": have == want if star or len(want) < 3 else version == want,
            "!=": have != want if star or len(want) < 3 else version != want,
            "~=": version >= want
            and have[: max(len(want) - 1, 1)] == want[: max(len(want) - 1, 1)],
        }[op]
        if not ok:
            return False
    return True


def _check_lock(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    spec = data.get("requires-python")
    if isinstance(spec, str) and not _allows(spec, (*PYTHON_VERSION, 99)):
        wanted = f"{PYTHON_VERSION[0]}.{PYTHON_VERSION[1]}"
        raise DependencyError(f"the lock needs Python {spec}, and the sandbox has {wanted}")
    packages: dict[str, dict[str, Any]] = {}
    for package in data.get("package", []):
        name, source = str(package.get("name")), package.get("source", {})
        if set(source) <= {"virtual", "editable"} and source:
            continue
        if source.get("registry") != INDEX:
            kind = next(iter(source), "an unknown source")
            where = source.get("registry") or source.get(kind)
            raise DependencyError(
                f"{name} comes from {kind} {where}, not from {INDEX}: only PyPI is allowed"
            )
        for item in package.get("wheels", []):
            host = str(item.get("url", "")).split("/")[2:3]
            if host != [FILES_HOST]:
                raise DependencyError(f"{name} has a wheel on {host[0] if host else '?'}")
        packages[f"{canonical(name)}=={package.get('version')}"] = package
    return packages


def _read_lock(raw: bytes) -> dict[str, dict[str, Any]]:
    try:
        return _check_lock(tomllib.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise DependencyError(f"uv.lock cannot be read: {error}") from error


def choose(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> Chosen | None:
    """The lock to use: uv.lock with pyproject.toml, else a requirements.txt that holds hashes,
    else nothing."""
    for name, raw in files.items():
        if len(raw) > MAX_FILE_BYTES:
            raise DependencyError(f"{name} is over {MAX_FILE_BYTES >> 20} MiB")
    if "uv.lock" in files:
        if "pyproject.toml" not in files:
            raise DependencyError("uv.lock is committed without pyproject.toml")
        _read_lock(files["uv.lock"])
        step = Step(
            EXPORT,
            {"uv.lock": files["uv.lock"], "pyproject.toml": files["pyproject.toml"]},
            EXPORT_ENV,
        )
        return Chosen("uv", export=step, lock=files["uv.lock"])
    text = files.get("requirements.txt", b"").decode("utf-8", errors="replace")
    if "--hash=" in text:
        return Chosen("requirements", text=text)
    return None


def resolve(chosen: Chosen, text: str) -> Resolved:
    """The checked list. For a uv.lock, each package must have a wheel in the lock."""
    found = parse(text)
    if chosen.lock is not None:
        locked = _read_lock(chosen.lock)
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
    r"Connection(?:Error| refused| reset| aborted)|Max retries exceeded|timed out|"
    r"Temporary failure|Name or service not known|Read timed out|HTTP error 5\d\d|"
    r"\b50[0234]\b|ProxyError|Network is unreachable|RemoteDisconnected",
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


def verify(resolved: Resolved, fetched: Path) -> int:
    """Check every wheel in `fetched` against a hash of the list, here on the host, and return
    how many wheels came."""
    allowed = set(HASH.findall(resolved.text))
    found = sorted(fetched.rglob("*"))
    for path in found:
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise DependencyError(f"{path.name} is not a plain file")
    wheels = [path for path in found if path.is_file()]
    for path in wheels:
        if path.parent != fetched or not path.name.endswith(".whl"):
            raise DependencyError(f"{path.relative_to(fetched)} is not a wheel in the download")
        if hashlib.sha256(path.read_bytes()).hexdigest() not in allowed:
            raise DependencyError(f"{path.name} does not match any hash in the lock")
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
        raise DependencyOutageError(f"the registry could not be reached: {_tail(text)}")
    if found is not None:
        name = found.group(1)
        url = context.env.get("PIP_INDEX_URL", INDEX_URL).rstrip("/")
        answered = context.probe(Step(("python", "-c", PAGE, f"{url}/{name.split('==')[0]}/")))
        status = int(answered.strip().splitlines()[-1]) if answered.strip() else 0
        if status == 404:
            raise DependencyError(f"{name} is not on the registry")
        if status != 200:
            raise DependencyOutageError(f"the registry answered {status or 'nothing'}")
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
    return f"{total / 1e6:.0f} MB; the largest are {largest}"


def fetch(resolved: Resolved) -> Step:
    return Step(FETCH, {"requirements.txt": resolved.text.encode()})


def install(resolved: Resolved) -> Step:
    return Step(("sh", "-c", INSTALL), {"requirements.txt": fallback_text(resolved).encode()})


NOTE = (
    "You have Python 3.12 and the {count} packages the committed lock lists, the default dev "
    "group included, in a virtual environment that comes first on PATH: python, pytest and the "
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
)

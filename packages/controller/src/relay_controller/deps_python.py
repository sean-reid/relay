"""Python: a uv.lock, or a requirements.txt with a hash on every entry, installed from wheels."""

import hashlib
import re
import tomllib
from collections.abc import Mapping
from typing import Any

from relay_controller.deps_types import Chosen, DependencyError, Ecosystem, Resolved, Step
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
    "/relay/wheels",
)
INSTALL = (
    f"set -e; python -m venv --without-pip {VENV}; pip --python {VENV}/bin/python install "
    "--no-index --find-links /relay/wheels --find-links /opt/relay/wheels --require-hashes "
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


def choose(files: Mapping[str, bytes]) -> Chosen | None:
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
    note=NOTE,
)

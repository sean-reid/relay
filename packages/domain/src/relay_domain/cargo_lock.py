"""The rules for a Cargo.lock that the controller and `agentctl init` share: which crates.io packages
it lists, and why relay cannot install them. The text is data; nothing in it becomes an option, a
path or a shell word."""

import re
import tomllib
from dataclasses import dataclass
from typing import Any

CRATES_IO = (
    "registry+https://github.com/rust-lang/crates.io-index",
    "sparse+https://index.crates.io/",
)
MAX_PACKAGES = 4000
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
VERSION = re.compile(
    r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}(?:-[0-9A-Za-z.-]{1,64})?(?:\+[0-9A-Za-z.-]{1,64})?"
)
CHECKSUM = re.compile(r"[0-9a-f]{64}")
FIX = "commit vendor/ with its config, or use a crates.io release"


class LockError(Exception):
    """The file cannot be used; the message names it and what the owner can do."""


@dataclass(frozen=True)
class CargoLock:
    """Every locked name with its versions, and the crates.io packages with their checksums,
    sorted."""

    names: dict[str, frozenset[str]]
    crates: tuple[tuple[str, str, str], ...]


def show(text: object) -> str:
    kept = "".join(c if c.isprintable() else "?" for c in str(text))
    return kept if len(kept) <= 120 else kept[:117] + "..."


def load(name: str, raw: bytes) -> dict[str, Any]:
    """The TOML of `raw` as data, or a LockError that names `name`: not UTF-8, not TOML, or so
    deeply nested that the parser gave up."""
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise LockError(f"{name} cannot be read: {show(error)}") from error


def _source_problem(name: str, version: str, source: str) -> str:
    if source.startswith("git+"):
        what = "a git dependency"
    elif source.startswith(("registry+", "sparse+")):
        what = "from another registry"
    else:
        what = "from a source relay does not know"
    return f"{name} {version} is {what} ({show(source)}); only crates.io is allowed: {FIX}"


def _packages(data: dict[str, Any]) -> list[dict[str, Any]]:
    packages = data.get("package", [])
    return (
        [item for item in packages if isinstance(item, dict)] if isinstance(packages, list) else []
    )


@dataclass(frozen=True)
class Opened:
    """A Cargo.lock that lists crates.io packages, read as TOML and not yet checked."""

    data: dict[str, Any]
    packages: list[dict[str, Any]]

    def read(self) -> CargoLock:
        """Check the rules: format 3 or 4, no package from another source, a sha256 on every
        crates.io package, no name listed twice. Raises LockError."""
        found = self.data.get("version")
        if found not in (3, 4):
            shown = "1 or 2" if found is None or found == 2 else show(found)
            raise LockError(
                f"Cargo.lock is format version {shown}; relay reads versions 3 and 4, which cargo "
                "1.78 and later write: commit one from a current cargo (cargo generate-lockfile)"
            )
        if len(self.packages) > MAX_PACKAGES:
            raise LockError(f"Cargo.lock has more than {MAX_PACKAGES} packages")
        return _check(self.packages)


def opened(raw: bytes) -> Opened | None:
    """The lock in `raw`, or None when it lists no crates.io package, whatever its format, because
    then relay installs nothing and the repository is as it was. Raises LockError only for a file
    that cannot be read."""
    data = load("Cargo.lock", raw)
    packages = _packages(data)
    if not any(item.get("source") in CRATES_IO for item in packages):
        return None
    return Opened(data, packages)


def read(raw: bytes) -> CargoLock | None:
    """`opened` and then its rules, for a caller with no committed vendor directory to consult."""
    found = opened(raw)
    return None if found is None else found.read()


def _check(packages: list[dict[str, Any]]) -> CargoLock:
    names: dict[str, set[str]] = {}
    crates: dict[tuple[str, str], str] = {}
    for item in packages:
        name, version = item.get("name"), item.get("version")
        if not (isinstance(name, str) and NAME.fullmatch(name)):
            raise LockError(f"Cargo.lock has a package named {show(name)}")
        if not (isinstance(version, str) and VERSION.fullmatch(version)):
            raise LockError(f"{name} has the version {show(version)} in Cargo.lock")
        names.setdefault(name, set()).add(version)
        source = item.get("source")
        if source is None:
            continue
        if source not in CRATES_IO:
            raise LockError(_source_problem(name, version, str(source)))
        checksum = item.get("checksum")
        if not (isinstance(checksum, str) and CHECKSUM.fullmatch(checksum)):
            raise LockError(f"{name} {version} has no sha256 checksum in Cargo.lock")
        if (name, version) in crates:
            raise LockError(f"{name} {version} is listed twice in Cargo.lock")
        crates[(name, version)] = checksum
    seen: set[tuple[str, str]] = set()
    for name, version in sorted(crates):
        if (name.lower(), version) in seen:
            raise LockError(f"{name} {version} is listed twice with different case")
        seen.add((name.lower(), version))
    return CargoLock(
        {n: frozenset(v) for n, v in names.items()},
        tuple((n, v, c) for (n, v), c in sorted(crates.items())),
    )

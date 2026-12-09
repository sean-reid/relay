"""Rust: a Cargo.lock of version 3 or 4, every crate downloaded from crates.io by relay and checked
against the sha256 the lock holds, then unpacked into a vendor directory cargo reads."""

import hashlib
import posixpath
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from relay_controller.deps_build import FETCHED
from relay_controller.deps_types import (
    Chosen,
    DependencyError,
    DependencyOutageError,
    Ecosystem,
    FetchContext,
    Resolved,
    Step,
)

CRATES = "registry+https://github.com/rust-lang/crates.io-index"
SPARSE = "sparse+https://index.crates.io/"
HOSTS = ("static.crates.io",)
MOUNT = "/.cargo"
MAX_LOCK_BYTES = 16 << 20
MAX_MANIFEST_BYTES = 1 << 20
MAX_PACKAGES = 4000
MAX_MANIFESTS = 500
SCRIPT = Path(__file__).with_name("deps_crates.py")
CONFIGS = (".cargo/config.toml", ".cargo/config")
TABLES = ("dependencies", "dev-dependencies", "build-dependencies")
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]{1,64})?(?:\+[0-9A-Za-z.-]{1,64})?")
CHECKSUM = re.compile(r"[0-9a-f]{64}")
LINE = re.compile(r"(?P<name>\S+) (?P<version>\S+) sha256:(?P<sha>[0-9a-f]{64})")
PART = re.compile(r"(\d+|[*xX])(?:\.(\d+|[*xX]))?(?:\.(\d+|[*xX]))?(?:-([0-9A-Za-z.-]+))?(?:\+.*)?")
OPERATOR = re.compile(r"\s*(=|>=|<=|>|<|~|\^)?\s*(\S+)\s*")

FETCH = (
    "python",
    "-I",
    "/relay/in/deps_crates.py",
    "fetch",
    "/relay/in/crates.txt",
    FETCHED,
)
UNPACK = (
    "python",
    "-I",
    "/relay/in/deps_crates.py",
    "unpack",
    "/relay/in/crates.txt",
    FETCHED,
    MOUNT,
)


def _show(text: object) -> str:
    kept = "".join(c if c.isprintable() else "?" for c in str(text))
    return kept if len(kept) <= 120 else kept[:117] + "..."


def _toml(name: str, raw: bytes) -> dict[str, Any]:
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise DependencyError(f"{name} cannot be read: {_show(error)}") from error


def _source_problem(name: str, version: str, source: str) -> str:
    if source.startswith("git+"):
        what, fix = "a git dependency", "publish it to crates.io, or commit vendor/ with its config"
    elif source.startswith(("registry+", "sparse+")):
        what, fix = (
            "from another registry",
            "use a crates.io release, or commit vendor/ with its config",
        )
    else:
        what, fix = "from a source relay does not know", "use a crates.io release"
    return f"{name} {version} is {what} ({_show(source)}); only crates.io is allowed: {fix}"


def _lock_packages(data: dict[str, Any]) -> list[dict[str, Any]]:
    found = data.get("version")
    if found not in (3, 4):
        shown = "1 or 2" if found is None or found == 2 else _show(found)
        raise DependencyError(
            f"Cargo.lock is format version {shown}; relay reads versions 3 and 4, which cargo "
            "1.78 and later write: commit one from a current cargo (cargo generate-lockfile)"
        )
    packages = data.get("package", [])
    if not isinstance(packages, list) or len(packages) > MAX_PACKAGES:
        raise DependencyError(f"Cargo.lock has more than {MAX_PACKAGES} packages")
    return [item for item in packages if isinstance(item, dict)]


def _locked(data: dict[str, Any]) -> tuple[dict[str, set[str]], list[tuple[str, str, str]]]:
    """Every locked name with its versions, and the crates.io packages with their checksums."""
    names: dict[str, set[str]] = {}
    crates: dict[tuple[str, str], str] = {}
    for item in _lock_packages(data):
        name, version = item.get("name"), item.get("version")
        if not (isinstance(name, str) and NAME.fullmatch(name)):
            raise DependencyError(f"Cargo.lock has a package named {_show(name)}")
        if not (isinstance(version, str) and VERSION.fullmatch(version)):
            raise DependencyError(f"{name} has the version {_show(version)} in Cargo.lock")
        names.setdefault(name, set()).add(version)
        source = item.get("source")
        if source is None:
            continue
        if source not in (CRATES, SPARSE):
            raise DependencyError(_source_problem(name, version, str(source)))
        checksum = item.get("checksum")
        if not (isinstance(checksum, str) and CHECKSUM.fullmatch(checksum)):
            raise DependencyError(f"{name} {version} has no sha256 checksum in Cargo.lock")
        if (name, version) in crates:
            raise DependencyError(f"{name} {version} is listed twice in Cargo.lock")
        crates[(name, version)] = checksum
    seen: set[tuple[str, str]] = set()
    for name, version in sorted(crates):
        if (name.lower(), version) in seen:
            raise DependencyError(f"{name} {version} is listed twice with different case")
        seen.add((name.lower(), version))
    return names, [(n, v, c) for (n, v), c in sorted(crates.items())]


Triple = tuple[int, int, int]


def _version(text: str) -> tuple[Triple, tuple[Any, ...]] | None:
    found = PART.fullmatch(text)
    if found is None or not found[1].isdigit():
        return None
    parts = tuple(int(x) if x and x.isdigit() else 0 for x in found.groups()[:3])
    pre = (
        tuple((0, int(i), "") if i.isdigit() else (1, 0, i) for i in found[4].split("."))
        if found[4]
        else None
    )
    return (parts[0], parts[1], parts[2]), ((1, ()) if pre is None else (0, pre))


def _clause(clause: str, version: str) -> bool | None:
    """Whether one comparator of a requirement allows `version`; None when it cannot be read."""
    found, have = OPERATOR.fullmatch(clause), _version(version)
    part = PART.fullmatch(found[2]) if found else None
    if found is None or part is None or have is None:
        return None
    op = found[1] or "^"
    if not part[1].isdigit():
        return True
    m = int(part[1])
    n = int(part[2]) if part[2] and part[2].isdigit() else None
    p = int(part[3]) if part[3] and part[3].isdigit() else None
    low = _version(f"{m}.{n or 0}.{p or 0}" + (f"-{part[4]}" if part[4] else ""))
    assert low is not None
    if n is None:
        end: Triple = (m + 1, 0, 0)
    elif p is None:
        end = (m, n + 1, 0)
    else:
        end = (m, n, p + 1)
    if op == "^":
        end = (
            (m + 1, 0, 0)
            if m > 0 or n is None
            else (0, n + 1, 0)
            if n > 0 or p is None
            else (0, 0, p + 1)
        )
    elif op == "~":
        end = (m + 1, 0, 0) if n is None else (m, n + 1, 0)
    below = have[0] < end
    return {
        "^": have >= low and below,
        "~": have >= low and below,
        "=": have >= low and below,
        ">=": have >= low,
        "<": have < low,
        ">": have >= (end, (0, ())) if p is None else have > low,
        "<=": below if p is None else have <= low,
    }[op]


def _allows(requirement: str, version: str) -> bool:
    """Whether `version` meets `requirement`. Anything this cannot read allows the version: cargo
    judges it later."""
    clauses = requirement.split(",")
    answers = [_clause(clause, version) for clause in clauses]
    if None in answers:
        return True
    have = _version(version)
    assert have is not None
    if have[1][0] == 0:
        named = [_version(c.strip().lstrip("=<>~^ ")) for c in clauses if "-" in c]
        if not any(n is not None and n[0] == have[0] and n[1][0] == 0 for n in named):
            return False
    return all(answers)


def _inside(manifest: str, path: object, who: str) -> None:
    """A path dependency of the manifest at `manifest` must stay in the repository."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        raise DependencyError(
            f"{who} has the path {_show(path)}, which is not inside the repository"
        )
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(manifest), path))
    if joined == ".." or joined.startswith("../"):
        raise DependencyError(f"{who} is at {_show(path)}, outside the repository: move it in")


def _specs(table: dict[str, Any], where: str) -> list[tuple[str, Any, str]]:
    found: list[tuple[str, Any, str]] = []
    for kind in TABLES:
        for key in (kind, kind.replace("-", "_")):
            if isinstance(table.get(key), dict):
                found += [(name, spec, where) for name, spec in table[key].items()]
    for config in (table.get("target") or {}).values():
        if isinstance(config, dict):
            found += _specs(config, where)
    return found


def _check_manifest(
    path: str, data: dict[str, Any], names: dict[str, set[str]], inherited: dict[str, Any]
) -> None:
    where = path
    specs = _specs(data, where)
    for patch in (data.get("patch") or {}).values():
        if isinstance(patch, dict):
            specs += [(name, spec, where) for name, spec in patch.items()]
    for name, spec, _ in specs:
        if isinstance(spec, str):
            spec = {"version": spec}
        if not isinstance(spec, dict):
            continue
        home = path
        if spec.get("workspace") is True:
            shared = inherited.get(name)
            shared = {"version": shared} if isinstance(shared, str) else shared
            if isinstance(shared, dict):
                spec, home = {**shared, **spec}, "Cargo.toml"
        for key, what in (("git", "a git dependency"), ("registry", "from another registry")):
            if key in spec:
                fix = "publish it to crates.io, or commit vendor/ with its config"
                raise DependencyError(
                    f"{name} in {where} is {what}; only crates.io is allowed: {fix}"
                )
        if "registry-index" in spec:
            raise DependencyError(
                f"{name} in {where} names a registry index; only crates.io is allowed"
            )
        if "path" in spec:
            _inside(home, spec["path"], f"{name} in {where}")
            continue
        wanted = spec.get("package", name)
        if spec.get("optional") or not isinstance(wanted, str) or wanted not in names:
            if not spec.get("optional") and isinstance(wanted, str):
                raise DependencyError(
                    f"Cargo.lock has no {wanted}, which {where} depends on: run cargo update -w "
                    "and commit Cargo.lock"
                )
            continue
        version = spec.get("version")
        if isinstance(version, str) and not any(_allows(version, have) for have in names[wanted]):
            raise DependencyError(
                f"Cargo.lock has {wanted} {', '.join(sorted(names[wanted]))}, and {where} "
                f"asks for {_show(version)}: run cargo update -w and commit Cargo.lock"
            )
    members = (data.get("workspace") or {}).get("members") or []
    for member in members if isinstance(members, list) else []:
        if isinstance(member, str) and not member.startswith("*"):
            _inside(path, member, f"the workspace member {_show(member)} of {where}")
    package = data.get("package")
    named = package.get("name") if isinstance(package, dict) else None
    if isinstance(named, str) and named not in names:
        raise DependencyError(
            f"Cargo.lock has no package {_show(named)}, which {where} defines: "
            "run cargo update -w and commit Cargo.lock"
        )


def _own_sources(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> bool:
    """Whether the repository commits its own vendor directory, which its cargo configuration
    names as a source. Any other source replacement cannot work with no network."""
    for name in CONFIGS:
        sources = _toml(name, files[name]).get("source") if name in files else None
        if not isinstance(sources, dict):
            continue
        found = False
        for table in sources.values():
            if not isinstance(table, dict) or "directory" not in table:
                continue
            where = table["directory"]
            if not isinstance(where, str) or where.startswith("/"):
                raise DependencyError(
                    f"{name} names the vendor directory {_show(where)}, which is not inside "
                    "the repository: commit it there and name it with a relative path"
                )
            if not committed(posixpath.normpath(where)):
                raise DependencyError(
                    f"{name} names the vendor directory {_show(where)}, which the commit does "
                    "not hold: run cargo vendor and commit the directory"
                )
            found = True
        if found:
            return True
        raise DependencyError(
            f"{name} replaces a source with something other than a vendor directory, which "
            "cannot be reached with no network: commit the crates with cargo vendor and name "
            "the directory there, or remove the [source] tables"
        )
    return False


def _glob(pattern: str) -> re.Pattern[str]:
    body = re.escape(pattern.strip("/")).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.compile(body.replace(r"\?", "[^/]"))


def more(found: Mapping[str, bytes], tracked: Callable[[], Sequence[str]]) -> tuple[str, ...]:
    """The member manifests of a workspace and the manifests of the root's path dependencies,
    for those the commit tracks."""
    if "Cargo.lock" not in found or "Cargo.toml" not in found:
        return ()
    try:
        root = tomllib.loads(found["Cargo.toml"].decode("utf-8"))
        if any(
            name in found and "source" in tomllib.loads(found[name].decode()) for name in CONFIGS
        ):
            return ()
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ()
    workspace: dict[str, Any] = root["workspace"] if isinstance(root.get("workspace"), dict) else {}
    patterns = [m for m in workspace.get("members", []) if isinstance(m, str)]
    skipped = [_glob(x) for x in workspace.get("exclude", []) if isinstance(x, str)]
    targets = [
        p for _, spec, _ in _specs(root, "") if isinstance(spec, dict) for p in [spec.get("path")]
    ]
    for table in (workspace.get("dependencies"), *(root.get("patch") or {}).values()):
        if isinstance(table, dict):
            targets += [s.get("path") for s in table.values() if isinstance(s, dict)]
    patterns += [t for t in targets if isinstance(t, str)]
    wanted = [_glob(posixpath.normpath(x)) for x in patterns if not x.startswith("/")]
    manifests = [p for p in tracked() if p.endswith("/Cargo.toml") and p not in found]
    return tuple(
        sorted(
            path
            for path in manifests
            if any(w.fullmatch(path.removesuffix("/Cargo.toml")) for w in wanted)
            and not any(x.fullmatch(path.removesuffix("/Cargo.toml")) for x in skipped)
        )
    )


def listing(crates: list[tuple[str, str, str]]) -> str:
    return "".join(f"{n} {v} sha256:{c}\n" for n, v, c in crates)


def parse(text: str) -> Resolved:
    """The list `text` holds, each line a crate, a version and a sha256, sorted."""
    entries = []
    for number, line in enumerate(text.splitlines(), 1):
        found = LINE.fullmatch(line)
        if not (found and NAME.fullmatch(found["name"]) and VERSION.fullmatch(found["version"])):
            raise DependencyError(f"line {number} of the crate list is not a crate and its sha256")
        entries.append((found["name"], found["version"], found["sha"]))
    body = listing(sorted(set(entries)))
    names = frozenset(f"{n}-{v}" for n, v, _ in entries)
    return Resolved(body, names, hashlib.sha256(body.encode()).hexdigest())


def choose(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> Chosen | None:
    """The crates to download: those Cargo.lock lists, after the lock, the manifests and the
    repository's own configuration have been checked. Nothing when there is no Cargo.lock, or
    when the repository replaces its own sources, as a committed vendor directory does."""
    if "Cargo.lock" not in files:
        return None
    for name, raw in files.items():
        limit = MAX_LOCK_BYTES if name == "Cargo.lock" else MAX_MANIFEST_BYTES
        if len(raw) > limit:
            raise DependencyError(f"{name} is over {limit >> 20} MiB")
    if _own_sources(files, committed):
        return None
    if "Cargo.toml" not in files:
        raise DependencyError("Cargo.lock is committed without Cargo.toml")
    names, crates = _locked(_toml("Cargo.lock", files["Cargo.lock"]))
    manifests = sorted(n for n in files if n == "Cargo.toml" or n.endswith("/Cargo.toml"))
    if len(manifests) > MAX_MANIFESTS:
        raise DependencyError(f"there are over {MAX_MANIFESTS} Cargo.toml files")
    parsed = {name: _toml(name, files[name]) for name in manifests}
    shared = (parsed.get("Cargo.toml", {}).get("workspace") or {}).get("dependencies") or {}
    for name, data in parsed.items():
        _check_manifest(name, data, names, shared if isinstance(shared, dict) else {})
    return Chosen("cargo", text=listing(crates), lock=files["Cargo.lock"])


def resolve(chosen: Chosen, text: str) -> Resolved:
    """The checked list, which must be the one the lock gives."""
    found = parse(text)
    if chosen.lock is not None:
        _, crates = _locked(_toml("Cargo.lock", chosen.lock))
        if found.text != listing(crates):
            raise DependencyError("the crate list does not match Cargo.lock")
    return found


def _step(resolved: Resolved, argv: tuple[str, ...]) -> Step:
    return Step(argv, {"crates.txt": resolved.text.encode(), "deps_crates.py": SCRIPT.read_bytes()})


def fetch(resolved: Resolved) -> Step:
    return _step(resolved, FETCH)


def install(resolved: Resolved) -> Step:
    return _step(resolved, UNPACK)


def verify(resolved: Resolved, fetched: Path) -> int:
    """Check every file of `fetched` against the lock's checksums, here on the host: each must be
    the `.crate` of one listed crate, and every listed crate must be there. Returns the count."""
    expected = {
        f"{n}-{v}.crate": c
        for n, v, c in (line.split(" ") for line in resolved.text.splitlines())
        for c in [c.removeprefix("sha256:")]
    }
    seen: set[str] = set()
    for path in sorted(fetched.rglob("*")):
        if path.is_symlink() or not path.is_file():
            raise DependencyError(f"{path.name} is not a plain file")
        if path.parent != fetched or path.name not in expected:
            raise DependencyError(f"{path.relative_to(fetched)} is not a crate the lock lists")
        with path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != expected[path.name]:
                raise DependencyError(f"{path.name} does not match the checksum in Cargo.lock")
        seen.add(path.name)
    missing = sorted(set(expected) - seen)
    if missing:
        raise DependencyError(f"{missing[0]} was not downloaded")
    return len(seen)


OUTAGE = re.compile(
    r"HTTP error 5\d\d|timed out|Connection|Temporary failure|Network is unreachable"
)


def _tail(text: str, lines: int = 4) -> str:
    kept = [line.strip() for line in text.strip().splitlines() if line.strip()][-lines:]
    return " | ".join(kept)


def fetch_failed(text: str, context: FetchContext) -> NoReturn:
    """Read the output of a fetch that ended with a status the program does not use."""
    if context.refused:
        raise DependencyError(
            f"a download was refused: {context.refused[0]} is not one of {', '.join(context.hosts)}"
        )
    if OUTAGE.search(text):
        raise DependencyOutageError(f"crates.io could not be reached: {_tail(text)}")
    raise DependencyError(f"the fetch failed: {_tail(text)}")


def install_failed(text: str) -> NoReturn:
    raise DependencyError(f"the install failed: {_tail(text)}")


def oversize(fetched: Path, total: int) -> str:
    found = sorted(((p.stat().st_size, p.name) for p in fetched.glob("*.crate")), reverse=True)
    largest = ", ".join(f"{name} ({size / 1e6:.0f} MB)" for size, name in found[:3])
    return f"{total / 1e6:.0f} MB; the largest are {largest}"


NOTE = (
    "Rust 1.100.1 (cargo, clippy, rustfmt), cc and Python 3.12 are on PATH; there is no make, git "
    "or pandoc. Use cargo build and cargo test. The {count} crates the committed Cargo.lock "
    "lists, for every platform, are in a read-only vendor directory that cargo reads in place of "
    "crates.io, so they build with no network. They were downloaded before your attempt from the "
    "lock at the commit this run started from, each checked against its sha256, with no crate "
    "code run; build scripts and procedural macros run in your builds, as they always do. You "
    "cannot add or change crates: changing Cargo.lock or a Cargo.toml in the tree changes "
    "nothing that is installed. A crate whose build script needs a system library, pkg-config, cmake or a download "
    "fails to build. There is no network, and nothing can be installed or fetched. CARGO_HOME, "
    "CARGO_NET_OFFLINE, CARGO_TARGET_DIR, CARGO_INCREMENTAL and CARGO_BUILD_JOBS are set; leave "
    "them alone. The root filesystem is read-only. You can write in the tree, where your task "
    "allows, and in /tmp (1 GB) and /home/sandbox (256 MB), which start empty and are discarded "
    "when the attempt ends; target goes in /tmp/target, and building into target/ in the tree "
    "throws the whole attempt away. Memory, counting what you put in /tmp and home, is limited "
    "to 3 GB. The tree has no .git."
)

RUST = Ecosystem(
    name="rust",
    environments=frozenset({"rust@1.100"}),
    reads=("Cargo.lock", "Cargo.toml", *CONFIGS),
    hosts=HOSTS,
    mount=MOUNT,
    path_dirs=(),
    variables={},
    choose=choose,
    resolve=resolve,
    fetch=fetch,
    install=install,
    verify=verify,
    fetch_failed=fetch_failed,
    install_failed=install_failed,
    oversize=oversize,
    note=NOTE,
    more=more,
)

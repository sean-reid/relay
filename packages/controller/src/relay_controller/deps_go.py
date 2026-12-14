"""Go: go.mod with go.sum, and go.work with go.work.sum, fetched as archives from the public module
proxy and unpacked by go into a module cache that sandboxes mount read-only."""

import hashlib
import posixpath
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

from relay_controller import deps_go_fetch
from relay_controller.deps_go_fetch import (
    HASH,
    MAX_MOD,
    MAX_PATH,
    MAX_VERSION,
    MODULE,
    VERSION,
    RefusedError,
    escape,
    info_text,
    mod_hash,
    zip_hash,
)
from relay_controller.deps_types import (
    MAX_MORE,
    Chosen,
    DependencyError,
    Ecosystem,
    FetchContext,
    Resolved,
    Step,
)
from relay_domain.dependency_files import GO_MODULE_READS

GO_VERSION = (1, 27, 4)
PRUNED = (1, 17)
HOSTS = ("proxy.golang.org", "storage.googleapis.com")
MOUNT = "/opt/relay-gomod"
MAX_FILE_BYTES = 5 << 20
MAX_GO_MOD_FILES = 64
MAX_MODULES = 3000
SKIPPED = ("vendor", "testdata")
VERBS = frozenset(
    {"module", "go", "toolchain", "godebug", "require", "exclude", "replace", "retract"}
    | {"tool", "ignore", "use"}
)
GO_LINE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?(?:(?:rc|beta)\d+)?")

INSTALL = (
    'set -e; cd /relay/in; go mod download "$@"; cd /relay/fetched; '
    "find . -name '*.mod' | while read -r f; do "
    'mkdir -p "$GOMODCACHE/cache/download/${f%/*}"; '
    'cp -n "$f" "$GOMODCACHE/cache/download/${f%/*}/"; done; '
    'find "$GOMODCACHE/cache/download" -name "*.zip" -delete; chmod -R a-w "$GOMODCACHE"'
)
INSTALL_ENV = {
    "GOMODCACHE": MOUNT,
    "GOPROXY": "file:///relay/fetched",
    "GOSUMDB": "off",
    "GOFLAGS": "-mod=readonly",
    "GOTOOLCHAIN": "local",
    "GOENV": "off",
    "GOWORK": "off",
    "CGO_ENABLED": "0",
    "GOCACHE": "/tmp/go-build",
    "GOPATH": "/tmp/gopath",
    "GOTMPDIR": "/tmp",
    "XDG_CONFIG_HOME": "/usr/local/etc",
}


@dataclass
class Manifest:
    """What a go.mod or go.work says that matters here."""

    path: str
    module: str = ""
    go: tuple[int, int, int] | None = None
    requires: list[tuple[str, str]] = field(default_factory=list)
    excludes: set[tuple[str, str]] = field(default_factory=set)
    replaces: list[tuple[str, str, str, str]] = field(default_factory=list)
    uses: list[str] = field(default_factory=list)


def _tokens(line: str, where: str) -> list[str]:
    found: list[str] = []
    i = 0
    while i < len(line):
        c = line[i]
        if c in " \t\r":
            i += 1
        elif line.startswith("//", i):
            break
        elif c in '"`':
            end = line.find(c, i + 1)
            if end < 0 or (c == '"' and "\\" in line[i:end]):
                raise DependencyError(f"{where} has a string relay cannot read")
            found.append(line[i + 1 : end])
            i = end + 1
        else:
            j = i
            while j < len(line) and line[j] not in " \t\r" and not line.startswith("//", j):
                j += 1
            found.append(line[i:j])
            i = j
    return found


def _statements(text: str, name: str) -> Iterator[tuple[str, list[str], str]]:
    block = ""
    for number, line in enumerate(text.splitlines(), 1):
        where = f"{name} line {number}"
        tokens = _tokens(line, where)
        if not tokens:
            continue
        if block:
            if tokens == [")"]:
                block = ""
            else:
                yield block, tokens, where
            continue
        if tokens[0] not in VERBS:
            raise DependencyError(f"{where}: {tokens[0]!r} is not a directive relay knows")
        if len(tokens) == 2 and tokens[1] == "(":
            block = tokens[0]
        else:
            yield tokens[0], tokens[1:], where
    if block:
        raise DependencyError(f"{name} has a block that is never closed")


def _release(found: re.Match[str] | None, text: str, where: str) -> tuple[int, int, int]:
    if found is None:
        raise DependencyError(f"{where}: {text!r} is not a Go version")
    major, minor, patch = found.groups()
    return int(major), int(minor), int(patch or 0)


def _check_version(want: tuple[int, int, int], what: str, name: str) -> None:
    if want > GO_VERSION:
        have = ".".join(map(str, GO_VERSION))
        need = ".".join(map(str, want))
        raise DependencyError(
            f"{name} asks for {what} {need}, and the sandbox has Go {have}; "
            f"lower the {what} line to {have} or less"
        )


def _manifest(name: str, raw: bytes) -> Manifest:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DependencyError(f"{name} is not UTF-8 text") from error
    found = Manifest(name)
    for verb, args, where in _statements(text, name):
        if verb == "module" and len(args) == 1:
            found.module = args[0]
        elif verb == "go" and len(args) == 1:
            found.go = _release(GO_LINE.fullmatch(args[0]), args[0], where)
            _check_version(found.go, "go", name)
        elif verb == "require" and len(args) == 2:
            found.requires.append((args[0], args[1]))
        elif verb == "exclude" and len(args) == 2:
            found.excludes.add((args[0], args[1]))
        elif verb == "use" and len(args) == 1:
            found.uses.append(args[0])
        elif verb == "replace":
            if "=>" not in args:
                raise DependencyError(f"{where}: replace has no =>")
            at = args.index("=>")
            old, new = args[:at], args[at + 1 :]
            if not (1 <= len(old) <= 2 and 1 <= len(new) <= 2):
                raise DependencyError(f"{where}: replace is not readable")
            found.replaces.append(
                (old[0], old[1] if len(old) > 1 else "", new[0], new[1] if len(new) > 1 else "")
            )
    return found


def _is_path(target: str) -> bool:
    return target in (".", "..") or target.startswith(("./", "../", "/", ".\\", "..\\"))


def _sums(name: str, raw: bytes) -> dict[tuple[str, str], str]:
    """The hashes in a go.sum: ('module version', 'go.mod' or 'zip') to its h1 hash."""
    found: dict[tuple[str, str], str] = {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DependencyError(f"{name} is not UTF-8 text") from error
    for number, line in enumerate(text.splitlines(), 1):
        fields = line.split()
        if not fields:
            continue
        if len(fields) != 3 or not HASH.fullmatch(fields[2]):
            raise DependencyError(
                f"{name} line {number} is not a module, a version and an h1 hash: "
                f"{line[:60]!r}; run go mod tidy"
            )
        module, version, digest = fields
        kind = "zip"
        if version.endswith("/go.mod"):
            version, kind = version[:-7], "go.mod"
        if len(module) > MAX_PATH or len(version) > MAX_VERSION:
            continue
        if found.setdefault((f"{module} {version}", kind), digest) != digest:
            raise DependencyError(f"{name} has two different hashes for {module} {version}")
    return found


def _fetchable(module: str, version: str, name: str) -> None:
    if len(module) > MAX_PATH or MODULE.fullmatch(module) is None:
        raise DependencyError(
            f"{name}: {module[:60]!r} is not a path the public module proxy serves; "
            "relay fetches only public modules"
        )
    if len(version) > MAX_VERSION or VERSION.fullmatch(version) is None:
        raise DependencyError(f"{name}: {module} {version[:40]!r} is not a release version")


def _local(base: str, target: str, replaced: str, committed: Callable[[str], bool]) -> None:
    """A replacement by a directory must sit inside the repository and hold a go.mod there."""
    if "\\" in target or target.startswith("/"):
        raise DependencyError(
            f"{replaced} is replaced by {target}, which is not inside the repository"
        )
    where = posixpath.normpath(posixpath.join(base, target))
    if where == ".." or where.startswith("../"):
        raise DependencyError(
            f"{replaced} is replaced by {target}, which is outside the repository: the sandbox "
            "has only the repository, so commit that code inside it or require a released version"
        )
    if not committed(posixpath.join("" if where == "." else where, "go.mod")):
        raise DependencyError(
            f"{replaced} is replaced by {target}, which has no go.mod in the commit"
        )


def _wanted(
    scope: list[Manifest],
    workspace: Manifest | None,
    own: Mapping[str, Mapping[tuple[str, str], str]],
    committed: Callable[[str], bool],
) -> dict[tuple[str, str], tuple[str, str]]:
    """(module, version) to (zip hash or '-', go.mod hash) for everything the scope needs: an
    archive for each required module, and the go.mod of every other module go.sum names."""
    archives: set[tuple[str, str]] = set()
    members = {item.module for item in scope} if workspace is not None else set()
    every: dict[tuple[str, str], str] = {}
    for item in scope:
        sums = own[item.path]
        every.update(sums)
        replaces = {
            (o, v): (n, nv, posixpath.dirname(item.path) or ".") for o, v, n, nv in item.replaces
        }
        if workspace is not None:
            replaces.update({(o, v): (n, nv, ".") for o, v, n, nv in workspace.replaces})
        for module, version in item.requires:
            if (module, version) in item.excludes:
                raise DependencyError(f"{item.path} requires {module} {version} and excludes it")
            if module in members:
                continue
            target = replaces.get((module, version)) or replaces.get((module, ""))
            if target is not None and _is_path(target[0]):
                _local(target[2], target[0], module, committed)
                continue
            if target is not None:
                module, version = target[:2]
            _fetchable(module, version, item.path)
            if (f"{module} {version}", "go.mod") not in sums:
                raise DependencyError(
                    f"{module} {version} is required by {item.path} but go.sum has no hash for "
                    "it: run go mod tidy and commit go.sum"
                )
            archives.add((module, version))
        if item.go is None or item.go[:2] < PRUNED:
            for key, kind in sums:
                if kind == "zip":
                    archives.add((key.split()[0], key.split()[1]))
    wanted: dict[tuple[str, str], tuple[str, str]] = {}
    for key, kind in every:
        module, version = key.split()
        if kind != "go.mod" or MODULE.fullmatch(module) is None:
            continue
        if VERSION.fullmatch(version) is None:
            continue
        zipped = every.get((key, "zip"), "-") if (module, version) in archives else "-"
        wanted[(module, version)] = (zipped, every[(key, "go.mod")])
    for module, version in archives:
        if (module, version) not in wanted:
            raise DependencyError(
                f"{module} {version} has an archive hash in go.sum but no go.mod hash"
            )
    return wanted


def _skipped(path: str) -> bool:
    return any(p in SKIPPED or p[:1] in (".", "_") for p in path.split("/")[:-1])


def _member(directory: str) -> str:
    """The go.mod a go.work `use` names, refusing a directory outside the commit."""
    where = posixpath.normpath(directory)
    if where == ".." or where.startswith(("../", "/")) or "\\" in directory:
        raise DependencyError(f"go.work uses {directory}, which is outside the repository")
    return posixpath.join("" if where == "." else where, "go.mod")


def _in_scope(
    files: Mapping[str, bytes],
) -> tuple[list[Manifest], list[str], Manifest | None]:
    """The modules that must be usable, the other go.mod files that are tried without blocking,
    and the workspace. A go.work's members are the modules; otherwise the root go.mod, and
    when there is neither, every go.mod."""
    names = sorted(n for n in files if posixpath.basename(n) == "go.mod" and not _skipped(n))
    if len(names) > MAX_GO_MOD_FILES:
        raise DependencyError(
            f"the commit has {len(names)} go.mod files; the limit is {MAX_GO_MOD_FILES}"
        )
    if "go.work" in files:
        work = _manifest("go.work", files["go.work"])
        if not work.uses:
            raise DependencyError("go.work has no use directive")
        members = [_member(directory) for directory in work.uses]
        for path, directory in zip(members, work.uses, strict=True):
            if path not in files:
                raise DependencyError(
                    f"go.work uses {directory}, which has no go.mod in the commit"
                )
        return [_manifest(path, files[path]) for path in members], [], work
    if "go.mod" in files:
        return [_manifest("go.mod", files["go.mod"])], [n for n in names if n != "go.mod"], None
    return [_manifest(n, files[n]) for n in names], [], None


def _text(wanted: Mapping[tuple[str, str], tuple[str, str]]) -> str:
    lines = sorted(f"{m} {v} {z} {g}" for (m, v), (z, g) in wanted.items())
    return "".join(f"{line}\n" for line in lines)


def _absorb(into: dict[tuple[str, str], str], more: Mapping[tuple[str, str], str]) -> None:
    for key, digest in more.items():
        if into.setdefault(key, digest) != digest:
            raise DependencyError(f"two go.sum files have different hashes for {key[0]}")


def _gather(
    scope: list[Manifest],
    workspace: Manifest | None,
    files: Mapping[str, bytes],
    committed: Callable[[str], bool],
) -> dict[tuple[str, str], tuple[str, str]]:
    union: dict[tuple[str, str], str] = {}
    own: dict[str, dict[tuple[str, str], str]] = {}
    for item in scope:
        sibling = posixpath.join(posixpath.dirname(item.path), "go.sum")
        own[item.path] = _sums(sibling, files[sibling]) if sibling in files else {}
        _absorb(union, own[item.path])
    if workspace is not None:
        if "go.work.sum" in files:
            _absorb(union, _sums("go.work.sum", files["go.work.sum"]))
        own = {item.path: union for item in scope}
    return _wanted(scope, workspace, own, committed)


def choose(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> Chosen | None:
    """The list a module cache is built from: every module the go.mod files that matter require,
    from go.sum, or nothing when the repository commits its dependencies in vendor/ or has none.
    Other go.mod files add what they can and never refuse."""
    if committed("vendor"):
        return None
    for name, raw in files.items():
        if len(raw) > MAX_FILE_BYTES:
            raise DependencyError(f"{name} is over {MAX_FILE_BYTES >> 20} MiB")
    scope, optional, workspace = _in_scope(files)
    if any(committed(posixpath.join(posixpath.dirname(m.path), "vendor")) for m in scope):
        return None
    wanted = _gather(scope, workspace, files, committed)
    for name in optional:
        try:
            extra = _gather([_manifest(name, files[name])], None, files, committed)
        except DependencyError:
            continue
        for key, (zipped, gomod) in extra.items():
            have = wanted.get(key)
            if have is None or (have[1] == gomod and have[0] == "-"):
                wanted[key] = (zipped, gomod)
    if not any(z != "-" for z, _ in wanted.values()):
        return None
    if len(wanted) > MAX_MODULES:
        raise DependencyError(f"the lock has {len(wanted)} modules; the limit is {MAX_MODULES}")
    return Chosen("go", text=_text(wanted))


def why_not(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> str:
    """One line on why a go.sum that is committed is not installed from, or nothing."""
    if "go.sum" in files and committed("vendor"):
        return (
            "go.sum is not used, so its modules are not installed: vendor/ is committed and is "
            "used as it is"
        )
    return ""


def more(found: Mapping[str, bytes], tracked: Callable[[], Sequence[str]]) -> tuple[str, ...]:
    """The go.mod and go.sum files to read after the root's: a go.work's members, or else every
    other module the commit tracks, nearest the root first. Nothing when the commit has a vendor
    directory, which wins. Nested modules beyond the limit are left out; a workspace that is over
    it, or a commit with no root module, is refused."""
    paths = tracked()
    if any(p.startswith("vendor/") for p in paths):
        return ()
    if "go.work" in found:
        work = _manifest("go.work", found["go.work"])
        dirs: list[str] = []
        for directory in work.uses:
            try:
                dirs.append(posixpath.dirname(_member(directory)))
            except DependencyError:
                continue
        names = [posixpath.join(d, n) for d in dict.fromkeys(dirs) for n in ("go.mod", "go.sum")]
        names = [n for n in names if n not in found]
        if len(names) > MAX_MORE:
            raise DependencyError(
                f"go.work uses {len(dirs)} modules; relay reads the go.mod and go.sum of at most "
                f"{MAX_MORE // 2}"
            )
        return tuple(names)
    nested = sorted(
        (
            p
            for p in paths
            if posixpath.basename(p) == "go.mod" and p != "go.mod" and not _skipped(p)
        ),
        key=lambda p: (p.count("/"), p),
    )
    names = [n for p in nested for n in (p, posixpath.join(posixpath.dirname(p), "go.sum"))]
    names = [n for n in names if n not in found]
    if "go.mod" in found:
        return tuple(names[: MAX_MORE - MAX_MORE % 2])
    if len(names) > MAX_MORE:
        raise DependencyError(
            f"the commit has {len(names) // 2} modules and no root go.mod or go.work; relay reads "
            f"at most {MAX_MORE // 2}"
        )
    return tuple(names)


def resolve(chosen: Chosen, text: str) -> Resolved:
    """The list again, read as hostile: four fields a line, a public module and a release, h1
    hashes, sorted. The names are the modules that have an archive."""
    names: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for number, line in enumerate(text.splitlines(), 1):
        fields = line.split()
        ok = len(fields) == 4 and MODULE.fullmatch(fields[0]) and VERSION.fullmatch(fields[1])
        if (
            not ok
            or not HASH.fullmatch(fields[3])
            or not (fields[2] == "-" or HASH.fullmatch(fields[2]))
        ):
            raise DependencyError(f"line {number} of the module list is not readable")
        if (fields[0], fields[1]) in seen:
            raise DependencyError(f"{fields[0]} {fields[1]} is listed twice")
        seen.add((fields[0], fields[1]))
        if fields[2] != "-":
            names.add(f"{fields[0]}@{fields[1]}")
    body = "".join(f"{line}\n" for line in sorted(text.splitlines()))
    if len(seen) > MAX_MODULES:
        raise DependencyError(f"the list has {len(seen)} modules; the limit is {MAX_MODULES}")
    return Resolved(body, frozenset(names), hashlib.sha256(body.encode()).hexdigest())


def fetch(resolved: Resolved) -> Step:
    script = Path(deps_go_fetch.__file__).read_bytes()
    return Step(
        ("python", "/relay/in/fetch.py"),
        {"fetch.py": script, "list": resolved.text.encode()},
        {"PYTHONDONTWRITEBYTECODE": "1"},
    )


def install(resolved: Resolved) -> Step:
    sums: list[str] = []
    archives: list[str] = []
    for line in resolved.text.splitlines():
        module, version, archive, digest = line.split()
        sums.append(f"{module} {version}/go.mod {digest}")
        if archive != "-":
            sums.append(f"{module} {version} {archive}")
            archives.append(f"{module}@{version}")
    files = {
        "go.mod": b"module relay.invalid/install\n\ngo 1.21\n",
        "go.sum": "".join(f"{line}\n" for line in sorted(sums)).encode(),
    }
    return Step(("sh", "-c", INSTALL, "sh", *archives), files, INSTALL_ENV)


def _tail(text: str, lines: int = 4) -> str:
    kept = [line.strip() for line in text.strip().splitlines() if line.strip()][-lines:]
    return " | ".join(kept)


def verify(resolved: Resolved, fetched: Path) -> int:
    """Check every file in `fetched` against the list, here on the host: each .mod and .zip is
    hashed again and must be the go.sum hash, the .info must be the one relay writes, and nothing
    else may be there, no link and no unexpected directory. Archives are read, never unpacked.
    Returns how many archives came."""
    expected: dict[Path, tuple[str, str, str, str]] = {}
    folders: set[Path] = {fetched}
    for line in resolved.text.splitlines():
        module, version, archive, digest = line.split()
        folder = fetched / escape(module) / "@v"
        folders.update([*folder.parents, folder])
        stem = escape(version)
        expected[folder / f"{stem}.mod"] = (module, version, "mod", digest)
        expected[folder / f"{stem}.info"] = (module, version, "info", "")
        if archive != "-":
            expected[folder / f"{stem}.zip"] = (module, version, "zip", archive)
    seen: set[Path] = set()
    for path in sorted(fetched.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise DependencyError(f"{path.name} in the download is not a plain file")
        if path.is_dir():
            if path not in folders:
                raise DependencyError(f"{path.relative_to(fetched)} is not in the lock")
            continue
        if path not in expected:
            raise DependencyError(f"{path.relative_to(fetched)} is not in the lock")
        seen.add(path)
        module, version, kind, digest = expected[path]
        try:
            if kind == "info":
                same = path.read_text("utf-8") == info_text(version)
            elif kind == "mod":
                same = path.stat().st_size <= MAX_MOD and mod_hash(path.read_bytes()) == digest
            else:
                same = zip_hash(path, module, version) == digest
        except RefusedError as error:
            raise DependencyError(str(error)) from error
        except (OSError, UnicodeDecodeError) as error:
            raise DependencyError(f"{module} {version} cannot be read: {error}") from error
        if not same:
            what = {"mod": "go.mod", "zip": "archive", "info": ".info"}[kind]
            raise DependencyError(f"{module} {version}: the {what} does not match go.sum")
    for path, (module, version, _, _) in expected.items():
        if path not in seen:
            raise DependencyError(f"{module} {version} did not come")
    return sum(1 for kind in expected.values() if kind[2] == "zip")


def fetch_failed(text: str, context: FetchContext) -> NoReturn:
    """A fetch that ended without saying why: the proxy refused a host, or the program broke."""
    if context.refused:
        raise DependencyError(
            f"a download was refused: {context.refused[0]} is not one of {', '.join(context.hosts)}"
        )
    raise DependencyError(f"the fetch failed: {_tail(text)}")


def install_failed(text: str) -> NoReturn:
    named = re.search(r"verifying (\S+@\S+): checksum mismatch", text)
    if named:
        raise DependencyError(f"{named.group(1)}: the archive does not match go.sum")
    if re.search(r"malformed file path|collision|unexpected file", text):
        raise DependencyError(f"an archive cannot be unpacked: {_tail(text)}")
    raise DependencyError(f"the install failed: {_tail(text)}")


def oversize(fetched: Path, total: int) -> str:
    found = sorted(((p.stat().st_size, p) for p in fetched.rglob("*.zip")), reverse=True)
    largest = ", ".join(
        f"{p.parent.parent.relative_to(fetched).as_posix()} ({size / 1e6:.0f} MB)"
        for size, p in found[:3]
    )
    return f"{total / 1e6:.0f} MB; the largest are {largest}"


NOTE = (
    "The {count} Go modules of the committed go.mod and go.sum are in a read-only module cache at"
    " /opt/relay-gomod, fetched before your attempt from the lock at the run's starting commit "
    "and checked against go.sum, with no package code run. go build, go test and go list work "
    "with GOFLAGS=-mod=readonly, GOPROXY=off and GOMODCACHE set; leave them alone. You cannot "
    "add, upgrade or remove modules: go get, go mod tidy and go mod download fail, and changing "
    "go.mod or go.sum in the tree changes nothing installed. Go 1.27.4 is on PATH, cgo is off; "
    "there is no compiler, make, git, pandoc or network. The root filesystem is read-only. Write "
    "in the tree where your task allows, and in /tmp (1 GB) and /home/sandbox (256 MB), which are"
    " discarded with the attempt. Memory is limited to 3 GB. The tree has no .git."
)

GO = Ecosystem(
    name="go",
    environments=frozenset({"go@1.27"}),
    reads=GO_MODULE_READS,
    hosts=HOSTS,
    mount=MOUNT,
    path_dirs=(),
    variables={"GOMODCACHE": MOUNT, "GOPROXY": "off", "GOFLAGS": "-mod=readonly"},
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
    optional=("go.mod", "go.work", "go.work.sum"),
    why_not=why_not,
    more_what="nested go.mod and go.sum files",
    more_optional=True,
    locks=("go.sum", "go.work.sum"),
    copies=("vendor",),
)

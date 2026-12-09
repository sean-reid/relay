"""Go: go.mod with go.sum, and go.work with go.work.sum, fetched as archives from the public module
proxy and unpacked by go into a module cache that sandboxes mount read-only."""

import hashlib
import posixpath
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from relay_controller import deps_go_fetch
from relay_controller.deps_go_fetch import HASH, MAX_PATH, MAX_VERSION, MODULE, VERSION
from relay_controller.deps_types import Chosen, DependencyError, Ecosystem, Resolved, Step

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
TOOLCHAIN = re.compile(r"go(\d+)\.(\d+)(?:\.(\d+))?(?:(?:rc|beta)\d+)?")

INSTALL = (
    'set -e; cd /relay/in; go mod download "$@"; cd /relay/wheels; '
    "find . -name '*.mod' | while read -r f; do "
    'mkdir -p "$GOMODCACHE/cache/download/${f%/*}"; '
    'cp -n "$f" "$GOMODCACHE/cache/download/${f%/*}/"; done; '
    'find "$GOMODCACHE/cache/download" -name "*.zip" -delete; chmod -R a-w "$GOMODCACHE"'
)
INSTALL_ENV = {
    "GOMODCACHE": MOUNT,
    "GOPROXY": "file:///relay/wheels",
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
        if verb == "go" and len(args) == 1:
            found.go = _release(GO_LINE.fullmatch(args[0]), args[0], where)
            _check_version(found.go, "go", name)
        elif verb == "toolchain" and len(args) == 1 and args[0] != "default":
            want = _release(TOOLCHAIN.fullmatch(args[0]), args[0], where)
            _check_version(want, "toolchain", name)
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


def _local(base: str, target: str, replaced: str, files: Mapping[str, bytes]) -> None:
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
    if posixpath.join("" if where == "." else where, "go.mod") not in files:
        raise DependencyError(
            f"{replaced} is replaced by {target}, which has no go.mod in the commit"
        )


def _wanted(
    scope: list[Manifest],
    workspace: Manifest | None,
    own: Mapping[str, Mapping[tuple[str, str], str]],
    files: Mapping[str, bytes],
) -> dict[tuple[str, str], tuple[str, str]]:
    """(module, version) to (zip hash or '-', go.mod hash) for everything the scope needs: an
    archive for each required module, and the go.mod of every other module go.sum names."""
    archives: set[tuple[str, str]] = set()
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
            target = replaces.get((module, version)) or replaces.get((module, ""))
            if target is not None and _is_path(target[0]):
                _local(target[2], target[0], module, files)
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


def _in_scope(files: Mapping[str, bytes]) -> tuple[list[Manifest], Manifest | None]:
    names = sorted(
        n
        for n in files
        if posixpath.basename(n) == "go.mod"
        and not any(p in SKIPPED or p[:1] in (".", "_") for p in n.split("/")[:-1])
    )
    if len(names) > MAX_GO_MOD_FILES:
        raise DependencyError(
            f"the commit has {len(names)} go.mod files; the limit is {MAX_GO_MOD_FILES}"
        )
    manifests = {n: _manifest(n, files[n]) for n in names}
    if "go.work" not in files:
        return list(manifests.values()), None
    work = _manifest("go.work", files["go.work"])
    if not work.uses:
        raise DependencyError("go.work has no use directive")
    chosen: list[Manifest] = []
    for directory in work.uses:
        where = posixpath.normpath(directory)
        if where == ".." or where.startswith(("../", "/")) or "\\" in directory:
            raise DependencyError(f"go.work uses {directory}, which is outside the repository")
        path = posixpath.join("" if where == "." else where, "go.mod")
        if path not in manifests:
            raise DependencyError(f"go.work uses {directory}, which has no go.mod in the commit")
        chosen.append(manifests[path])
    return chosen, work


def _text(wanted: Mapping[tuple[str, str], tuple[str, str]]) -> str:
    lines = sorted(f"{m} {v} {z} {g}" for (m, v), (z, g) in wanted.items())
    return "".join(f"{line}\n" for line in lines)


def _absorb(into: dict[tuple[str, str], str], more: Mapping[tuple[str, str], str]) -> None:
    for key, digest in more.items():
        if into.setdefault(key, digest) != digest:
            raise DependencyError(f"two go.sum files have different hashes for {key[0]}")


def choose(files: Mapping[str, bytes]) -> Chosen | None:
    """The list a module cache is built from: every module the committed go.mod files require, from
    go.sum, or nothing when the repository commits its dependencies in vendor/ or has none."""
    for name, raw in files.items():
        if len(raw) > MAX_FILE_BYTES:
            raise DependencyError(f"{name} is over {MAX_FILE_BYTES >> 20} MiB")
    if any(n.endswith("vendor/modules.txt") for n in files):
        return None
    scope, workspace = _in_scope(files)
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
    wanted = _wanted(scope, workspace, own, files)
    if not any(z != "-" for z, _ in wanted.values()):
        return None
    if len(wanted) > MAX_MODULES:
        raise DependencyError(f"the lock has {len(wanted)} modules; the limit is {MAX_MODULES}")
    return Chosen("go", text=_text(wanted))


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


NOTE = (
    "The {count} Go modules the committed go.mod and go.sum name are in a read-only module cache "
    f"at {MOUNT}: go build, go test, go vet and go list work on the packages of this repository "
    "with GOFLAGS=-mod=readonly, GOPROXY=off and GOMODCACHE set; leave them alone. They were "
    "fetched before your attempt from the lock at the commit this run started from, checked "
    "against go.sum, with no package code run. You cannot add, upgrade or remove modules: "
    "go get, go mod tidy, go mod download and go list -m all fail, and changing go.mod or "
    "go.sum in the tree changes nothing installed, so a requirement that is not in the cache "
    "fails the build. Go 1.27.4 is on PATH, cgo is off, and there is no C compiler, make, git or "
    "pandoc. There is no network. The root filesystem and the module cache are read-only. You "
    "can write in the tree, where your task allows, and in /tmp (512 MB) and /home/sandbox "
    "(256 MB), which start empty and are discarded when the attempt ends; the build cache goes "
    "in /tmp. Memory, counting what you put in /tmp and home, is limited to 2 GB. The tree has "
    "no .git."
)

GO = Ecosystem(
    name="go",
    environments=frozenset({"go@1.27"}),
    reads=(
        "go.mod",
        "go.sum",
        "go.work",
        "go.work.sum",
        "**/go.mod",
        "**/go.sum",
        "**/vendor/modules.txt",
    ),
    hosts=HOSTS,
    mount=MOUNT,
    path_dirs=(),
    variables={"GOMODCACHE": MOUNT, "GOPROXY": "off", "GOFLAGS": "-mod=readonly"},
    choose=choose,
    resolve=resolve,
    fetch=fetch,
    install=install,
    note=NOTE,
)

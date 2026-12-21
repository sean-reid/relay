"""Node: a package-lock.json or npm-shrinkwrap.json, installed from registry tarballs."""

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

from relay_controller import deps_browsers, deps_node_run
from relay_controller.deps_types import (
    Chosen,
    Companion,
    DependencyError,
    Ecosystem,
    FetchContext,
    Resolved,
    Step,
)
from relay_domain.dependency_files import (
    NODE_LOCKS,
    NODE_MANIFEST,
    NODE_OTHER_LOCKS,
    is_git_source,
)

REGISTRY = "registry.npmjs.org"
MOUNT = "/opt/relay-node"
MAX_LOCK_BYTES = 24 << 20
MAX_MANIFEST_BYTES = 1 << 20
MAX_PACKAGES = 6000
LOCKS = NODE_LOCKS
OTHER_LOCKS = NODE_OTHER_LOCKS
COMMITTED = ".npm-cache"
FIELDS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
SCRIPT = Path(__file__).with_name("deps_node_run.py")

NAME = re.compile(r"(?:@[A-Za-z0-9][A-Za-z0-9._~-]{0,213}/)?[A-Za-z0-9][A-Za-z0-9._~-]{0,213}")
PART = re.compile(r"[A-Za-z0-9@][A-Za-z0-9._~@-]{0,213}")
FOLDER = re.compile(r"[^/\x00-\x1f\x7f\\]{1,255}")
NOT_FOLDERS = frozenset({".", "..", ".git", "node_modules"})
VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]{0,127}")
COMMAND = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
PLATFORM = re.compile(r"!?[a-z0-9_-]{1,32}")
URL = re.compile(
    rf"https://{re.escape(REGISTRY)}/((?:@[A-Za-z0-9][A-Za-z0-9._~-]*(?:/|%2[fF]))?"
    r"[A-Za-z0-9][A-Za-z0-9._~-]*)"
    r"/-/([A-Za-z0-9._~+-]+)\.tgz"
)
EXACT = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
SIZES = {"sha512": 64, "sha384": 48, "sha256": 32}
STRENGTH = ("sha512", "sha384", "sha256")
WEAK = "sha1"

LINK_FARM = (
    "for d; do d=${d#./}; p=/work; rest=${d%node_modules}; rest=${rest%/}; "
    'while [ -n "$rest" ]; do c=${rest%%/*}; '
    'if [ "$c" = "$rest" ]; then rest=; else rest=${rest#*/}; fi; p="$p/$c"; '
    'if [ -L "$p" ]; then echo "relay: $p is a link, so node_modules cannot be put under it" >&2; '
    "exit 1; fi; "
    'if [ -e "$p" ] && [ ! -d "$p" ]; then '
    'echo "relay: $p is not a folder, so node_modules cannot be put under it" >&2; exit 1; fi; '
    "done; "
    't="/work/$d"; rm -rf -- "$t" || exit 1; mkdir -p -- "$t" || exit 1; '
    f'for e in "{MOUNT}/$d"/* "{MOUNT}/$d"/.[!.]*; do '
    '[ -e "$e" ] || [ -L "$e" ] || continue; '
    'ln -s -- "$e" "$t/${e##*/}" || exit 1; done; done'
)
SETUP = (
    f"cd {MOUNT} 2>/dev/null || exit 0; "
    f"find . -name node_modules -type d -prune -exec sh -c '{LINK_FARM}' sh {{}} +"
)


def _read_json(raw: bytes, name: str, limit: int) -> dict[str, Any]:
    if len(raw) > limit:
        raise DependencyError(f"{name} is over {limit >> 20} MiB")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise DependencyError(f"{name} cannot be read: {error}") from error
    if not isinstance(data, dict):
        raise DependencyError(f"{name} is not a JSON object")
    return data


def _specs(source: Mapping[str, Any], where: str) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for field in FIELDS:
        value = source.get(field, {})
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            raise DependencyError(f"{where} has {field} that is not a map of names to ranges")
        found[field] = dict(value)
    return found


def _same_specs(
    manifest: Mapping[str, Any], entry: Mapping[str, Any], file: str, owner: str
) -> None:
    wanted, locked = _specs(manifest, file), _specs(entry, "package-lock.json")
    for field in FIELDS:
        for name in sorted(wanted[field].keys() | locked[field].keys()):
            if wanted[field].get(name) != locked[field].get(name):
                asks = wanted[field].get(name, "nothing")
                lists = locked[field].get(name, "nothing")
                raise DependencyError(
                    f"{owner} does not match its lock: {file} asks for {name} {asks} in {field}"
                    f" and the lock has {lists}; run npm install and commit the lock"
                )


def _integrity(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DependencyError(
            f"{name} has no integrity hash in the lock; run npm install to add it"
        )
    best: tuple[int, str] | None = None
    weak = False
    for token in value.split():
        algorithm, _, encoded = token.partition("-")
        if algorithm == WEAK:
            weak = True
        if algorithm not in SIZES:
            continue
        try:
            size = len(base64.b64decode(encoded, validate=True))
        except (binascii.Error, ValueError):
            size = -1
        if size != SIZES[algorithm]:
            raise DependencyError(f"{name} has an integrity hash that is not valid {algorithm}")
        rank = -STRENGTH.index(algorithm)
        if best is None or rank > best[0]:
            best = (rank, token)
    if best is None:
        why = "only a sha1 hash" if weak else "no sha256, sha384 or sha512 hash"
        raise DependencyError(f"{name} has {why} in the lock; delete the lock and run npm install")
    return best[1]


def _platform(name: str, entry: Mapping[str, Any], field: str) -> list[str]:
    value = entry.get(field)
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if (
        not isinstance(value, list)
        or len(value) > 16
        or not all(isinstance(v, str) and PLATFORM.fullmatch(v) for v in value)
    ):
        raise DependencyError(f"{name} has a {field} list the lock cannot be trusted on")
    return sorted(value)


def _commands(name: str, entry: Mapping[str, Any]) -> dict[str, str]:
    value = entry.get("bin")
    if value is None:
        return {}
    if isinstance(value, str):
        value = {name.rsplit("/", 1)[-1]: value}
    if not isinstance(value, dict) or len(value) > 64:
        raise DependencyError(f"{name} has a bin the lock cannot be trusted on")
    found: dict[str, str] = {}
    for command, target in value.items():
        if not (isinstance(command, str) and COMMAND.fullmatch(command)):
            raise DependencyError(
                f"{name} has a command named {command!r}, which is not a plain name"
            )
        if not isinstance(target, str) or len(target) > 512 or "\0" in target or "\\" in target:
            raise DependencyError(f"{name} has a command {command} with a path that is not plain")
        found[command] = target
    return found


def _folder(part: str) -> bool:
    return bool(FOLDER.fullmatch(part)) and part.lower() not in NOT_FOLDERS


def _chain(key: str) -> list[str] | None:
    """The package names a lock key passes through, [] for the key of a folder of the repo, or
    None for a key that is neither: a repo folder, then node_modules and package names."""
    parts = key.split("/")
    first = parts.index("node_modules") if "node_modules" in parts else len(parts)
    if not all(_folder(part) for part in parts[:first]):
        return None
    names: list[str] = []
    here: list[str] = []
    seen = False
    for part in parts[first:]:
        if part == "node_modules":
            if here and seen:
                names.append("/".join(here))
            here, seen = [], True
        elif PART.fullmatch(part):
            here.append(part)
        else:
            return None
    if seen:
        if not here:
            return None
        names.append("/".join(here))
    return names if all(NAME.fullmatch(n) for n in names) else None


def _repo_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    parts = value.split("/")
    return value if all(_folder(p) for p in parts) else None


def _kind(value: str) -> str:
    low = value.lower()
    if is_git_source(low):
        return "a git source"
    if low.startswith(("file:", "/", ".", "~")):
        return "a file outside the registry"
    if low.startswith("http://"):
        return "a plain http URL"
    return "a URL"


def _registry(name: str, key: str, entry: Mapping[str, Any], real: str) -> dict[str, Any]:
    resolved = entry["resolved"]
    if not isinstance(resolved, str) or len(resolved) > 2048:
        raise DependencyError(f"{name} has a resolved value the lock cannot be trusted on")
    if not resolved.startswith("https://"):
        raise DependencyError(
            f"{name} comes from {_kind(resolved)} ({resolved[:120]}): relay installs only releases "
            f"from {REGISTRY}; publish it there or commit .npm-cache"
        )
    try:
        host = urlsplit(resolved).hostname
    except ValueError:
        host = None
    if host != REGISTRY:
        raise DependencyError(
            f"{name} comes from {host or 'an unreadable URL'}, not {REGISTRY}: private registries "
            "and other hosts are not supported; publish it to the public registry or commit "
            ".npm-cache"
        )
    found = URL.fullmatch(resolved)
    if found is None:
        raise DependencyError(
            f"{name} has a resolved URL that is not a registry tarball: {resolved[:120]}"
        )
    version = entry.get("version")
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise DependencyError(f"{name} has no usable version in the lock")
    if found[1].replace("%2f", "/").replace("%2F", "/") != real:
        raise DependencyError(f"{name} has a resolved URL for {found[1]}, which is not {real}")
    return {
        "path": key,
        "name": real,
        "version": version,
        "url": resolved,
        "integrity": _integrity(name, entry.get("integrity")),
        "os": _platform(name, entry, "os"),
        "cpu": _platform(name, entry, "cpu"),
        "libc": _platform(name, entry, "libc"),
        "bin": _commands(name, entry),
    }


def _linked(
    name: str, key: str, entry: Mapping[str, Any], packages: Mapping[str, Any]
) -> dict[str, Any]:
    target = entry.get("resolved")
    inside = _repo_path(target)
    if inside is None or inside in (".", ".."):
        raise DependencyError(
            f"{name} links to {str(target)[:120]}, which is not a folder inside the repository; "
            "relay installs only what the lock holds and the repository's own packages"
        )
    if inside not in packages:
        raise DependencyError(f"{name} links to {inside}, which the lock does not list")
    return {"path": key, "name": name, "link": inside, "bin": _commands(name, packages[inside])}


def entries(lock: bytes, manifest: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """What the lock installs, one entry per path, sorted. Raises DependencyError, naming the
    package, for anything that is not a hashed release from the public registry or a package of
    the repository itself."""
    data = _read_json(lock, "package-lock.json", MAX_LOCK_BYTES)
    version = data.get("lockfileVersion")
    if version == 1 or version is None:
        raise DependencyError(
            "package-lock.json is lockfileVersion 1 (npm 6); run npm install with npm 7 or "
            "later and commit the new lock"
        )
    if version not in (2, 3):
        raise DependencyError(
            f"package-lock.json has lockfileVersion {version}; relay reads 2 and 3"
        )
    packages = data.get("packages")
    if not isinstance(packages, dict) or not all(isinstance(v, dict) for v in packages.values()):
        raise DependencyError("package-lock.json has no packages map")
    if len(packages) > MAX_PACKAGES:
        raise DependencyError(f"the lock has {len(packages)} packages; the limit is {MAX_PACKAGES}")
    if manifest is not None and "" in packages:
        _same_specs(manifest, packages[""], "package.json", "package.json")
    folded: dict[str, str] = {}
    found: list[dict[str, Any]] = []
    for key, entry in packages.items():
        if key == "":
            continue
        chain = _chain(key)
        if chain is None and _repo_path(key) is None:
            raise DependencyError(f"the lock has a package path that is not plain: {key[:120]!r}")
        if folded.setdefault(key.lower(), key) != key:
            raise DependencyError(
                f"the lock has {key} and {folded[key.lower()]}, which differ only by case"
            )
        if not chain:
            continue
        name = chain[-1]
        if entry.get("inBundle") is True:
            version_ = entry.get("version")
            if not isinstance(version_, str) or not VERSION.fullmatch(version_):
                raise DependencyError(f"{name} has no usable version in the lock")
            found.append({"path": key, "name": name, "version": version_, "bundled": True})
            continue
        real = entry.get("name", name)
        if not isinstance(real, str) or not NAME.fullmatch(real):
            raise DependencyError(f"{name} has a name the lock cannot be trusted on")
        if entry.get("link") is True:
            found.append(_linked(name, key, entry, packages))
        elif "resolved" not in entry:
            raise DependencyError(
                f"{name} has no resolved URL in the lock; run npm install and commit it"
            )
        else:
            found.append(_registry(name, key, entry, real))
    return sorted(found, key=lambda e: e["path"])


def render(found: list[dict[str, Any]]) -> Resolved:
    lines = [json.dumps(e, sort_keys=True, separators=(",", ":")) for e in found]
    body = "".join(f"{line}\n" for line in lines)
    names = frozenset(f"{e['name']}@{e.get('version', 'link')}" for e in found)
    return Resolved(body, names, hashlib.sha256(body.encode()).hexdigest())


def parse(lock: bytes, manifest: Mapping[str, Any] | None = None) -> Resolved:
    return render(entries(lock, manifest))


def _lock_in(files: Mapping[str, bytes]) -> bytes | None:
    return next((files[name] for name in LOCKS if name in files), None)


def _linked_paths(found: list[dict[str, Any]]) -> list[str]:
    return sorted({e["link"] for e in found if "link" in e})


def _workspace_manifests(
    lock: bytes, found: list[dict[str, Any]], files: Mapping[str, bytes]
) -> None:
    packages = json.loads(lock)["packages"]
    for item in found:
        target = item.get("link")
        if target is None:
            continue
        where = f"{target}/package.json"
        if where not in files:
            raise DependencyError(
                f"{item['name']} links to {target}, which has no package.json in the commit"
            )
        _same_specs(
            _read_json(files[where], where, MAX_MANIFEST_BYTES), packages[target], where, where
        )


def more(files: Mapping[str, bytes], tracked: Callable[[], Sequence[str]]) -> tuple[str, ...]:
    """The package.json of each folder the lock links into node_modules."""
    lock = _lock_in(files)
    if lock is None:
        return ()
    try:
        return tuple(f"{target}/package.json" for target in _linked_paths(entries(lock)))
    except DependencyError:
        return ()


def choose(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> Chosen | None:
    """The lock to use: npm-shrinkwrap.json, else package-lock.json, with package.json. A
    committed .npm-cache is used as it is, and a repo with no lock is left alone."""
    if committed(COMMITTED):
        return None
    lock = _lock_in(files)
    raw_manifest = files.get("package.json")
    if lock is None:
        return None
    if raw_manifest is None:
        raise DependencyError("a lock is committed without package.json")
    manifest = _read_json(raw_manifest, "package.json", MAX_MANIFEST_BYTES)
    found = entries(lock, manifest)
    _workspace_manifests(lock, found, files)
    return Chosen("npm", text=render(found).text, lock=lock)


def why_not(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> str:
    """One line on why a lock that is committed is not installed from, or nothing."""
    if committed(COMMITTED) and _lock_in(files) is not None:
        return (
            f"package-lock.json is not used, so its packages are not installed: {COMMITTED} is "
            "committed and is used as it is"
        )
    others = [name for name in OTHER_LOCKS if name in files]
    if others and _lock_in(files) is None:
        return (
            f"{others[0]} is not used, so its packages are not installed: relay installs only "
            "from package-lock.json or npm-shrinkwrap.json"
        )
    return ""


def resolve(chosen: Chosen, text: str) -> Resolved:
    """The list as the containers will read it, checked again line by line."""
    if chosen.lock is None:
        raise DependencyError("the lock is missing")
    found = parse(chosen.lock)
    if found.text != text:
        raise DependencyError("the list does not match the lock it came from")
    return found


def fetch(resolved: Resolved) -> Step:
    return Step(
        ("python", "-I", "/relay/in/run.py", "fetch"),
        {"run.py": SCRIPT.read_bytes(), "list.jsonl": resolved.text.encode()},
    )


def install(resolved: Resolved) -> Step:
    return Step(
        ("python", "-I", "/relay/in/run.py", "install", MOUNT),
        {"run.py": SCRIPT.read_bytes(), "list.jsonl": resolved.text.encode()},
    )


def _digest(path: Path, algorithm: str) -> bytes:
    hasher = deps_node_run.ALGORITHMS[algorithm]()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            hasher.update(chunk)
    return hasher.digest()


def verify(resolved: Resolved, fetched: Path) -> int:
    """Check every file of `fetched` on the host: a plain tarball of the list, named as the
    fetch names it, whose hash is the lock's. Return how many came."""
    listed = {
        deps_node_run.file_name(e): e
        for e in map(json.loads, resolved.text.splitlines())
        if "url" in e
    }
    count = 0
    for path in sorted(fetched.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise DependencyError(f"{path.name} is not a plain file")
        if path.is_dir():
            raise DependencyError(f"{path.relative_to(fetched)} is a folder in the download")
        entry = listed.get(path.name) if path.parent == fetched else None
        if entry is None:
            raise DependencyError(f"{path.relative_to(fetched)} is not a tarball the lock lists")
        algorithm, digest = deps_node_run.expected(entry["integrity"])
        if _digest(path, algorithm) != digest:
            raise DependencyError(
                f"the download does not match the hash in the lock: {entry['name']}@{entry['version']}"
            )
        count += 1
    return count


def _tail(text: str, lines: int = 6) -> str:
    kept = [line.strip() for line in text.strip().splitlines() if line.strip()][-lines:]
    return " | ".join(kept)


def fetch_failed(text: str, context: FetchContext) -> NoReturn:
    if context.refused:
        raise DependencyError(
            f"a download was refused: {context.refused[0]} is not one of {', '.join(context.hosts)}"
        )
    raise DependencyError(f"the fetch failed: {_tail(text)}")


def install_failed(text: str) -> NoReturn:
    said = next((x for x in text.splitlines() if x.startswith("relay-install:")), "")
    if said:
        raise DependencyError(said.removeprefix("relay-install:").strip())
    raise DependencyError(f"the install failed: {_tail(text)}")


def oversize(fetched: Path, total: int) -> str:
    found = sorted(((p.stat().st_size, p.name) for p in fetched.glob("*.tgz")), reverse=True)
    largest = ", ".join(
        f"{name.rsplit('-', 1)[0]} ({size / 1e6:.0f} MB)" for size, name in found[:3]
    )
    return f"{total / 1e6:.0f} MB; the largest are {largest}"


NOTE = (
    "node_modules holds the {count} packages of the committed lock, dev dependencies included, "
    "installed before your attempt from the lock at the run's starting commit, from registry "
    "tarballs checked against its integrity hashes. No package code ran. You cannot add or change"
    " packages: changing package-lock.json or package.json in the tree changes nothing installed."
    " Packages are read-only links; do not write inside one. Locked commands run through npx and "
    "npm scripts, not PATH. Node 26.14.0 and Python 3.12 are on PATH; there is no compiler, make,"
    " git, pandoc or network. The CI and NPM_CONFIG_ variables are set; leave them alone. The "
    "root filesystem is read-only. Write in the tree where your task allows, and in /tmp (512 MB)"
    " and /home/sandbox (256 MB), which are discarded with the attempt. Memory is limited to 2 "
    "GB. The tree has no .git."
)


NODE = Ecosystem(
    name="node",
    environments=frozenset({"node@26"}),
    reads=(NODE_MANIFEST, *LOCKS, *OTHER_LOCKS),
    hosts=(REGISTRY,),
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
    setup=("sh", "-c", SETUP),
    optional=("package.json", *OTHER_LOCKS),
    why_not=why_not,
    more_what="workspace package.json files",
    locks=LOCKS,
    copies=(COMMITTED,),
)


BROWSER_NOTE = (
    "node_modules holds the {count} packages of the committed lock, installed before your attempt "
    "from registry tarballs checked against its integrity hashes. No package code ran. Chromium "
    "and its headless shell, at the builds the locked playwright-core names, are installed beside "
    "them and found through PLAYWRIGHT_BROWSERS_PATH; there is no Firefox or WebKit. You cannot "
    "add or change packages. Packages are read-only links; do not write inside one. Locked "
    "commands run through npx and npm scripts, not PATH. Node 26.14.0 and Python 3.12 are on PATH; "
    "there is no compiler, make, git, pandoc or network. The CI and NPM_CONFIG_ variables are "
    "set; leave them alone. The root filesystem is read-only. Write in the tree where your task "
    "allows, and in /tmp (512 MB) and /home/sandbox (256 MB), which are discarded with the attempt. "
    "Memory is limited to 3 GB. The tree has no .git."
)

NODE_BROWSER = replace(
    NODE,
    name="node-browser",
    environments=frozenset({"node@26-browser"}),
    note=BROWSER_NOTE,
    companion=Companion(
        lambda root: deps_browsers.ecosystem(
            root / deps_browsers.RECORD, frozenset({"node@26-browser"})
        ),
        deps_browsers.playwright_inputs,
    ),
)

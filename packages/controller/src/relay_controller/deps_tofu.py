"""OpenTofu: the providers of a `.terraform.lock.hcl`, each package downloaded from the registry
the lock names and checked against the lock's `h1:` and `zh:` hashes, then laid out as a packed
filesystem mirror the sandbox's tofu reads."""

import base64
import hashlib
import re
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NoReturn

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
from relay_domain.dependency_files import TOFU_LOCK

LOCK = TOFU_LOCK
COMMITTED = ".tofu-mirror"
REGISTRIES = ("registry.opentofu.org", "registry.terraform.io")
HOSTS = (
    *REGISTRIES,
    "releases.hashicorp.com",
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
)
MOUNT = "/.tofu-providers"
CONFIG = f"{MOUNT}/tofu.tfrc"
MAX_LOCK_BYTES = 4 << 20
MAX_PROVIDERS = 200
MAX_ENTRIES = 5000
MAX_UNPACKED_BYTES = 2 << 30
SCRIPT = Path(__file__).with_name("deps_tofu_fetch.py")
BLOCK = re.compile(r'^provider\s+"([^"]*)"\s*\{(.*?)^\}', re.MULTILINE | re.DOTALL)
VERSION_LINE = re.compile(r'^\s*version\s*=\s*"([^"]*)"\s*$', re.MULTILINE)
HASHES = re.compile(r"^\s*hashes\s*=\s*\[(.*?)\]", re.MULTILINE | re.DOTALL)
ADDRESS = re.compile(
    r"((?!.*\.\.)[a-z0-9][a-z0-9.-]{0,252})/([A-Za-z0-9_-]{1,64})/([a-z0-9_-]{1,64})"
)
VERSION = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}(?:-[0-9A-Za-z.-]{1,64})?")
HASH = re.compile(r"(?:h1:[A-Za-z0-9+/]{43}=|zh:[0-9a-f]{64})")
PACKAGE = re.compile(r"terraform-provider-([a-z0-9_-]+)_(.+)_linux_(amd64|arm64)\.zip")
RC = (
    f'provider_installation {{\n  filesystem_mirror {{\n    path = "{MOUNT}/mirror"\n  }}\n'
    '  direct {\n    exclude = ["*/*/*"]\n  }\n}\n'
)
FETCH = ("python", "-I", "/relay/in/deps_tofu_fetch.py", "/relay/in/providers.txt", FETCHED)
INSTALL = (
    "sh",
    "-c",
    f"mkdir {MOUNT}/mirror && cp -R {FETCHED}/. {MOUNT}/mirror/ && cp /relay/in/tofu.tfrc {CONFIG}",
)

Entry = tuple[str, str, tuple[str, ...]]


def listing(entries: list[Entry]) -> str:
    return "".join(f"{a} {v} {','.join(h)}\n" for a, v, h in entries)


def parse(text: str) -> Resolved:
    """The list `text` holds, each line a provider address, a version and its hashes, sorted."""
    entries: list[Entry] = []
    for number, line in enumerate(text.splitlines(), 1):
        parts = line.split(" ")
        if len(parts) != 3 or not (
            ADDRESS.fullmatch(parts[0]) and VERSION.fullmatch(parts[1]) and parts[2]
        ):
            raise DependencyError(f"line {number} of the provider list is not a provider")
        hashes = tuple(parts[2].split(","))
        if not all(HASH.fullmatch(item) for item in hashes):
            raise DependencyError(f"line {number} of the provider list has a hash that is not one")
        entries.append((parts[0], parts[1], hashes))
    body = listing(sorted(set(entries)))
    names = frozenset(f"{a}@{v}" for a, v, _ in entries)
    return Resolved(body, names, hashlib.sha256(body.encode()).hexdigest())


def read_lock(data: bytes) -> list[Entry]:
    """The providers of a lock file, each with the hashes it records."""
    if len(data) > MAX_LOCK_BYTES:
        raise DependencyError(f"{LOCK} is over {MAX_LOCK_BYTES >> 20} MiB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise DependencyError(f"{LOCK} is not UTF-8") from None
    found: list[Entry] = []
    for block in BLOCK.finditer(text):
        address, body = block[1], block[2]
        version, hashes = VERSION_LINE.search(body), HASHES.search(body)
        if not ADDRESS.fullmatch(address):
            raise DependencyError(f"{LOCK} names {address!r}, which is not a provider address")
        host = address.split("/")[0]
        if host not in REGISTRIES:
            raise DependencyError(
                f"{address} is from {host}; relay downloads providers only from "
                f"{' and '.join(REGISTRIES)}"
            )
        if version is None or not VERSION.fullmatch(version[1]):
            raise DependencyError(f"{LOCK} gives {address} no version it can use")
        listed = re.findall(r'"([^"]*)"', hashes[1]) if hashes else []
        if not listed or not all(HASH.fullmatch(item) for item in listed):
            raise DependencyError(f"{LOCK} gives {address} no hashes, or one that is not a hash")
        found.append((address, version[1], tuple(sorted(set(listed)))))
    if len(found) > MAX_PROVIDERS:
        raise DependencyError(f"{LOCK} lists {len(found)} providers; the limit is {MAX_PROVIDERS}")
    return sorted(found)


def choose(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> Chosen | None:
    """The providers of the lock, unless the commit holds its own mirror, which is used as it is."""
    if LOCK not in files or committed(COMMITTED):
        return None
    entries = read_lock(files[LOCK])
    return Chosen("tofu", text=listing(entries), lock=files[LOCK])


def why_not(files: Mapping[str, bytes], committed: Callable[[str], bool]) -> str:
    if LOCK in files and committed(COMMITTED):
        return (
            f"{LOCK} is not used, so its providers are not installed: {COMMITTED} is committed "
            "and is used as it is"
        )
    return ""


def resolve(chosen: Chosen, text: str) -> Resolved:
    """The checked list, which must be the one the lock gives."""
    found = parse(text)
    if chosen.lock is not None and found.text != listing(read_lock(chosen.lock)):
        raise DependencyError(f"the provider list does not match {LOCK}")
    return found


def _step(resolved: Resolved, argv: tuple[str, ...]) -> Step:
    files = {
        "providers.txt": resolved.text.encode(),
        "deps_tofu_fetch.py": SCRIPT.read_bytes(),
        "tofu.tfrc": RC.encode(),
    }
    return Step(argv, files)


def fetch(resolved: Resolved) -> Step:
    return _step(resolved, FETCH)


def install(resolved: Resolved) -> Step:
    return _step(resolved, INSTALL)


def zh_of(path: Path) -> str:
    """The `zh:` hash of a provider package: the sha256 of the archive."""
    with path.open("rb") as handle:
        return f"zh:{hashlib.file_digest(handle, 'sha256').hexdigest()}"


def h1_of(path: Path) -> str:
    """The `h1:` hash of a provider package, computed over the files in the archive without
    unpacking it to disk."""
    lines = []
    total = 0
    with zipfile.ZipFile(path) as archive:
        infos = sorted(archive.infolist(), key=lambda info: info.filename)
        if len(infos) > MAX_ENTRIES:
            raise DependencyError(f"{path.name} holds over {MAX_ENTRIES} entries")
        for info in infos:
            if info.is_dir():
                continue
            if "\n" in info.filename:
                raise DependencyError(f"{path.name} has an entry whose name holds a newline")
            total += info.file_size
            if total > MAX_UNPACKED_BYTES:
                raise DependencyError(f"{path.name} unpacks to over {MAX_UNPACKED_BYTES >> 20} MiB")
            digest = hashlib.sha256()
            with archive.open(info) as stream:
                while chunk := stream.read(1 << 20):
                    digest.update(chunk)
            lines.append(f"{digest.hexdigest()}  {info.filename}\n")
    summary = hashlib.sha256("".join(lines).encode()).digest()
    return f"h1:{base64.b64encode(summary).decode()}"


def package_hashes(path: Path) -> tuple[str, str]:
    return zh_of(path), h1_of(path)


def _matches(path: Path, recorded: set[str]) -> bool:
    """Whether the package has a hash the lock records; the archive is opened only when no `zh:`
    hash matches and the lock records an `h1:`."""
    if zh_of(path) in recorded:
        return True
    if not any(item.startswith("h1:") for item in recorded):
        return False
    try:
        return h1_of(path) in recorded
    except (zipfile.BadZipFile, OSError) as error:
        raise DependencyError(f"{path.name} is not a readable archive: {error}") from error


def verify(resolved: Resolved, fetched: Path) -> int:
    """Check every file of `fetched` against the lock's hashes, here on the host: each must be the
    package of one listed provider, each listed provider must be there, and its `zh:` or `h1:`
    hash must be one the lock records. Returns the count."""
    expected = {
        (host, namespace, kind, version): set(hashes.split(","))
        for address, version, hashes in (line.split(" ") for line in resolved.text.splitlines())
        for host, namespace, kind in [address.split("/")]
    }
    seen: set[tuple[str, str, str, str]] = set()
    for path in sorted(fetched.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise DependencyError(f"{path.name} is not a plain file")
        if path.is_dir():
            continue
        parts = path.relative_to(fetched).parts
        named = PACKAGE.fullmatch(parts[-1])
        if named is None or len(parts) != 4 or named[1] != parts[2]:
            raise DependencyError(f"{path.relative_to(fetched)} is not a package the lock lists")
        key = (parts[0], parts[1], parts[2], named[2])
        if key not in expected or key in seen:
            raise DependencyError(f"{path.relative_to(fetched)} is not a package the lock lists")
        if not _matches(path, expected[key]):
            arch = f"linux_{named[3]}"
            if not any(item.startswith("zh:") for item in expected[key]):
                raise DependencyError(
                    f"the lock records no hash for {arch}; run `tofu providers lock "
                    "-platform=linux_amd64 -platform=linux_arm64`"
                )
            raise DependencyError(f"{path.name} does not match any hash in {LOCK}")
        seen.add(key)
    missing = sorted(set(expected) - seen)
    if missing:
        raise DependencyError(f"{missing[0][2]} {missing[0][3]} was not downloaded")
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
        raise DependencyOutageError(
            f"the registry could not be reached: {_tail(text)}", network=True
        )
    raise DependencyError(f"the fetch failed: {_tail(text)}")


def install_failed(text: str) -> NoReturn:
    raise DependencyError(f"the install failed: {_tail(text)}")


def oversize(fetched: Path, total: int) -> str:
    found = sorted(((p.stat().st_size, p.name) for p in fetched.rglob("*.zip")), reverse=True)
    largest = ", ".join(f"{name} ({size / 1e6:.0f} MB)" for size, name in found[:3])
    return f"{total / 1e6:.0f} MB; the largest are {largest}"


NOTE = (
    "OpenTofu 1.13.11, tflint 0.66.0 (aws ruleset 0.50.0), trivy 0.77.0 and Python 3.12 are "
    "on PATH; no compiler, make, git or pandoc. The {count} providers of the committed "
    ".terraform.lock.hcl are in a read-only mirror at /.tofu-providers, checked against its "
    "hashes. Run tofu init -backend=false -input=false first, and use mock_provider in tofu "
    "test. No network, no credentials: nothing is planned or applied. You cannot add "
    "providers; any other fails init, and changing the lock or required_providers changes "
    "nothing installed. The tofu, tflint and trivy variables are set; leave them alone. The "
    "root filesystem is read-only. Write in the tree where your task allows, and in /tmp "
    "(512 MB) and /home/sandbox (256 MB), discarded with the attempt. Memory is limited to "
    "2 GB. The tree has no .git."
)

TOFU = Ecosystem(
    name="tofu",
    environments=frozenset({"tofu@1"}),
    reads=(LOCK,),
    hosts=HOSTS,
    mount=MOUNT,
    path_dirs=(),
    variables={"TF_CLI_CONFIG_FILE": CONFIG},
    choose=choose,
    resolve=resolve,
    fetch=fetch,
    install=install,
    verify=verify,
    fetch_failed=fetch_failed,
    install_failed=install_failed,
    oversize=oversize,
    note=NOTE,
    why_not=why_not,
    locks=(LOCK,),
    copies=(COMMITTED,),
)

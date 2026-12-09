"""The two programs the npm dependency steps run inside the environment's image.

`fetch` downloads every tarball the list names, over the proxy, and checks each against the
lock's integrity. `install` unpacks them into the mount. Neither runs any package code, and
neither reads an npm configuration. The module is standard library only, because a container
runs it as a file.
"""

import base64
import hashlib
import http.client
import json
import os
import platform
import posixpath
import stat
import sys
import tarfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

LIST = "/relay/in/list.jsonl"
TARBALLS = "/relay/fetched"
REFUSED = 3
OUTAGE = 4
WORKERS = 6
ATTEMPTS = 3
MAX_TARBALL_BYTES = 256 << 20
MAX_TOTAL_BYTES = 1 << 30
MAX_UNPACKED_BYTES = 768 << 20
MAX_MEMBERS = 40_000
MAX_PATH_BYTES = 4096
MAX_PARTS = 128
CHUNK = 1 << 16
UMASK = os.umask(0)
os.umask(UMASK)
TREE = "/work"
ARCHES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
ALGORITHMS = {"sha512": hashlib.sha512, "sha384": hashlib.sha384, "sha256": hashlib.sha256}


class RefusalError(Exception):
    pass


def current() -> dict[str, str]:
    libc = "glibc" if platform.libc_ver()[0] == "glibc" else "musl"
    machine = platform.machine().lower()
    return {"os": "linux", "cpu": ARCHES.get(machine, machine), "libc": libc}


def allowed(listed: list[str] | None, value: str) -> bool:
    """npm's rule for `os`, `cpu` and `libc`: a name on a deny list rules a package out, and
    when any plain names are listed, `value` must be one of them."""
    if not listed:
        return True
    if f"!{value}" in listed:
        return False
    plain = [item for item in listed if not item.startswith("!")]
    return not plain or value in plain


def wanted(entry: dict[str, Any], where: dict[str, str]) -> bool:
    return all(allowed(entry.get(key), where[key]) for key in ("os", "cpu", "libc"))


def entries() -> list[dict[str, Any]]:
    with open(LIST, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def file_name(entry: dict[str, Any]) -> str:
    """A name for the tarball of `entry` that is unique per path and tells a person which
    package it is."""
    stamp = hashlib.sha256(entry["path"].encode()).hexdigest()[:16]
    label = f"{entry['name'].replace('/', '+')[:80]}@{entry['version'][:40]}"
    return f"{label}-{stamp}.tgz"


def expected(integrity: str) -> tuple[str, bytes]:
    algorithm, _, encoded = integrity.partition("-")
    return algorithm, base64.b64decode(encoded)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def download(entry: dict[str, Any], target: Path) -> int:
    """Fetch the tarball of `entry` into `target`, hashing as it arrives. Raises RefusalError for
    a body that does not match its integrity or an answer no retry changes, and OSError for
    anything a retry may fix."""
    algorithm, digest = expected(entry["integrity"])
    label = f"{entry['name']}@{entry['version']}"
    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(entry["url"], headers={"User-Agent": "relay-deps"})
    hasher = ALGORITHMS[algorithm]()
    size = 0
    temporary = target.with_suffix(".part")
    try:
        with opener.open(request, timeout=30) as response, open(temporary, "wb") as out:
            promised = response.headers.get("Content-Length")
            if promised is not None and promised.isdigit() and int(promised) > MAX_TARBALL_BYTES:
                raise RefusalError(f"{label} is over {MAX_TARBALL_BYTES >> 20} MiB")
            while chunk := response.read(CHUNK):
                size += len(chunk)
                if size > MAX_TARBALL_BYTES:
                    raise RefusalError(f"{label} is over {MAX_TARBALL_BYTES >> 20} MiB")
                hasher.update(chunk)
                out.write(chunk)
            if promised is not None and promised.isdigit() and size != int(promised):
                raise OSError(f"the connection closed after {size} of {promised} bytes of {label}")
    except urllib.error.HTTPError as error:
        temporary.unlink(missing_ok=True)
        if error.code in (429, 500, 502, 503, 504):
            raise OSError(f"the registry answered {error.code} for {label}") from error
        if error.code == 404:
            raise RefusalError(f"{label} is not on the registry") from error
        raise RefusalError(f"the registry answered {error.code} for {label}") from error
    except http.client.HTTPException as error:
        temporary.unlink(missing_ok=True)
        raise OSError(f"the connection broke while downloading {label}: {error!r}") from error
    except OSError as error:
        temporary.unlink(missing_ok=True)
        if "Tunnel connection failed" in str(error) and "failed: 5" not in str(error):
            raise RefusalError(f"the download of {label} was refused by the proxy") from error
        raise
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    if hasher.digest() != digest:
        temporary.unlink(missing_ok=True)
        raise RefusalError(f"the download does not match the hash in the lock: {label}")
    temporary.rename(target)
    return size


def fetch_one(entry: dict[str, Any], folder: Path) -> int:
    target = folder / file_name(entry)
    for attempt in range(ATTEMPTS):
        try:
            return download(entry, target)
        except OSError as error:
            if attempt == ATTEMPTS - 1:
                raise
            print(f"retrying {entry['name']}: {error}", flush=True)
            time.sleep(1 + attempt * 2)
    raise AssertionError("unreachable")


def attempt(entry: dict[str, Any], folder: Path) -> tuple[int, str, int]:
    """(status, text, bytes) for one tarball: 0 when it arrived, REFUSED for what the lock's
    author must fix, OUTAGE for what a retry may fix."""
    try:
        return 0, "", fetch_one(entry, folder)
    except RefusalError as error:
        return REFUSED, str(error), 0
    except OSError as error:
        return OUTAGE, f"{entry['name']}@{entry['version']}: {error}", 0


def fetch() -> int:
    folder = Path(TARBALLS)
    where = current()
    listed = [e for e in entries() if "url" in e]
    todo = [e for e in listed if wanted(e, where)]
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(lambda e: attempt(e, folder), todo))
    for status, label in ((REFUSED, "relay-fetch: refused "), (OUTAGE, "relay-fetch: ")):
        for found, text, _ in results:
            if found == status:
                print(label + text, file=sys.stderr)
                return status
    total = sum(size for _, _, size in results)
    if total > MAX_TOTAL_BYTES:
        print(
            f"relay-fetch: refused {total >> 20} MiB of tarballs is over the limit", file=sys.stderr
        )
        return REFUSED
    print(f"{len(todo)} tarballs, {total} bytes, {len(listed) - len(todo)} for other platforms")
    return 0


def clean(name: str) -> list[str]:
    """The parts of an archive path with its first directory removed, or RefusalError for a path
    that is absolute, climbs, or holds a character no package needs."""
    if "\\" in name or "\0" in name or name.startswith("/"):
        raise RefusalError(f"the archive path {name!r} is not a plain relative path")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise RefusalError(f"the archive path {name!r} climbs out of the package")
    return parts[1:]


class Names:
    """The paths of one archive so far, folded to lower case, so a clash between two names or
    between a file and a directory is found whatever the filesystem does with case."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.spelled: dict[str, str] = {}
        self.kinds: dict[str, str] = {}

    def add(self, parts: list[str], kind: str) -> str:
        relative = "/".join(parts)
        folded = relative.lower()
        if self.spelled.setdefault(folded, relative) != relative:
            raise RefusalError(
                f"{self.label} has {relative} and {self.spelled[folded]}, which differ only by case"
            )
        prefix = ""
        for part in parts[:-1]:
            prefix = f"{prefix}/{part}" if prefix else part
            if self.kinds.setdefault(prefix.lower(), "d") != "d":
                raise RefusalError(f"{self.label} has {relative} below a file")
        if self.kinds.setdefault(folded, kind) != kind:
            raise RefusalError(f"{self.label} has {relative} as a file and a directory")
        return relative


def write(source: Any, target: Path, size: int, mode: int, label: str) -> None:
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "wb") as out:
        written = 0
        while chunk := source.read(CHUNK):
            written += len(chunk)
            if written > size:
                raise RefusalError(f"{label}: {target.name} is longer than its header says")
            out.write(chunk)
    if mode & UMASK:
        os.chmod(target, mode)


def bundled_ok(relative: str, kind: str, bundled: tuple[str, ...]) -> bool:
    """Whether a member with a node_modules part is one the lock bundles: it is inside a bundled
    path, or it is a folder on the way to one."""
    return any(
        relative == path
        or relative.startswith(f"{path}/")
        or (kind == "d" and path.startswith(f"{relative}/"))
        for path in bundled
    )


def unpack(tarball: Path, destination: Path, label: str, bundled: tuple[str, ...] = ()) -> int:
    """Write the files of `tarball` under `destination`: no links, no device files, no name that
    differs from another only by case, nothing outside `destination`, no node_modules except
    the paths in `bundled`, bounded in size."""
    names = Names(label)
    unpacked = 0
    count = 0
    destination.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tarball, "r|gz") as archive:
            for member in archive:
                count += 1
                if count > MAX_MEMBERS:
                    raise RefusalError(f"{label} has more than {MAX_MEMBERS} files")
                if (
                    len(member.name.encode(errors="surrogateescape")) > MAX_PATH_BYTES
                    or member.name.count("/") >= MAX_PARTS
                ):
                    raise RefusalError(
                        f"{label} has a path over {MAX_PATH_BYTES} bytes or {MAX_PARTS} parts"
                    )
                if not (member.isfile() or member.isdir()):
                    continue
                try:
                    parts = clean(member.name)
                except RefusalError as error:
                    raise RefusalError(f"{label}: {error}") from error
                if not parts:
                    continue
                relative = names.add(parts, "d" if member.isdir() else "f")
                if "node_modules" in parts and not bundled_ok(
                    relative, "d" if member.isdir() else "f", bundled
                ):
                    raise RefusalError(f"{label} holds {relative}, which the lock does not bundle")
                target = destination / relative
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                unpacked += member.size
                if unpacked > MAX_UNPACKED_BYTES:
                    raise RefusalError(
                        f"{label} unpacks to more than {MAX_UNPACKED_BYTES >> 20} MiB"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                assert source is not None
                write(source, target, member.size, 0o755 if member.mode & 0o100 else 0o644, label)
    except (tarfile.TarError, OSError, EOFError) as error:
        raise RefusalError(f"{label}: the tarball cannot be unpacked: {error}") from error
    return unpacked


def link_bins(root: Path, entry: dict[str, Any]) -> None:
    """Link each command the package lists into the `.bin` of the node_modules it sits in, and
    make its file executable, as npm does. A name already taken keeps its first owner."""
    path = entry["path"]
    split = path.rfind("node_modules/") + len("node_modules/")
    modules, name = root / path[: split - 1], path[split:]
    for command, relative in sorted((entry.get("bin") or {}).items()):
        inside = posixpath.normpath(relative)
        link = modules / ".bin" / command
        if inside.startswith(("/", "..")) or link.is_symlink() or link.exists():
            continue
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(f"../{name}/{inside}")
        file = root / path / inside
        if "link" not in entry and file.is_file() and not file.is_symlink():
            file.chmod(stat.S_IMODE(file.stat().st_mode) | 0o755)


def verified(tarball: Path, integrity: str) -> bool:
    algorithm, digest = expected(integrity)
    hasher = ALGORITHMS[algorithm]()
    with open(tarball, "rb") as handle:
        while chunk := handle.read(CHUNK):
            hasher.update(chunk)
    return hasher.digest() == digest


def unpacked(root: Path, entry: dict[str, Any], bundled: list[str]) -> str:
    label = f"{entry['name']}@{entry['version']}"
    tarball = Path(TARBALLS) / file_name(entry)
    if not tarball.is_file() or not verified(tarball, entry["integrity"]):
        return f"{label} was not fetched or does not match its integrity"
    try:
        inside = f"{entry['path']}/"
        unpack(
            tarball,
            root / entry["path"],
            label,
            tuple(p[len(inside) :] for p in bundled if p.startswith(inside)),
        )
    except RefusalError as error:
        return str(error)
    return ""


def install(root: Path) -> int:
    where = current()
    chosen = sorted((e for e in entries() if wanted(e, where)), key=lambda e: e["path"])
    registry = [e for e in chosen if "url" in e]
    bundled = [e["path"] for e in chosen if e.get("bundled")]
    with ThreadPoolExecutor(WORKERS) as pool:
        failures = [
            text for text in pool.map(lambda e: unpacked(root, e, bundled), registry) if text
        ]
    if failures:
        print(f"relay-install: {failures[0]}", file=sys.stderr)
        return 1
    for entry in chosen:
        if "url" in entry:
            link_bins(root, entry)
        elif "link" in entry:
            place = root / entry["path"]
            place.parent.mkdir(parents=True, exist_ok=True)
            place.symlink_to(f"{TREE}/{entry['link']}")
            link_bins(root, entry)
    print(f"relay-install: {len(registry)} packages")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "fetch":
        return fetch()
    if len(argv) >= 3 and argv[1] == "install":
        return install(Path(argv[2]))
    print("usage: deps_node_run.py fetch | install MOUNT", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

"""The two programs the browser dependency steps run inside the environment's image.

`fetch` downloads each archive the list names, over the proxy, following redirects only to hosts
the list allows. `install` unpacks them into the mount and marks each browser complete, as
Playwright's own installer does. Neither runs any browser or package code. The module is standard
library only, because a container runs it as a file.
"""

import http.client
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

LIST = "/relay/in/list.jsonl"
ARCHIVES = "/relay/fetched"
REFUSED = 3
OUTAGE = 4
ATTEMPTS = 4
MAX_ARCHIVE_BYTES = 400 << 20
MAX_UNPACKED_BYTES = 1200 << 20
MAX_MEMBERS = 5000
MAX_REDIRECTS = 3
MAX_WAIT_SECONDS = 60
CHUNK = 1 << 16
MARKER = "INSTALLATION_COMPLETE"
RETRYABLE = (429, 500, 502, 503, 504)


class RefusalError(Exception):
    pass


class AwayError(OSError):
    """An answer a retry may change; `wait` is the server's Retry-After, when it gave one."""

    def __init__(self, message: str, wait: float = 0.0) -> None:
        super().__init__(message)
        self.wait = wait


def entries() -> list[dict[str, Any]]:
    with open(LIST, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def archive_path(entry: dict[str, Any]) -> Path:
    return Path(ARCHIVES) / f"{entry['dir']}.zip"


def retry_after(value: str | None) -> float:
    if value is not None and value.strip().isdigit():
        return min(float(value), MAX_WAIT_SECONDS)
    return 0.0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def open_at(url: str, hosts: list[str], label: str) -> Any:
    """The response for `url`, following at most MAX_REDIRECTS redirects, each to https on a listed
    host."""
    opener = urllib.request.build_opener(NoRedirect)
    for _ in range(MAX_REDIRECTS + 1):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in hosts:
            raise RefusalError(f"{label} was sent to {parts.hostname}, which is not allowed")
        request = urllib.request.Request(url, headers={"User-Agent": "relay-deps"})
        try:
            return opener.open(request, timeout=30)
        except urllib.error.HTTPError as error:
            if error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
                url = urllib.parse.urljoin(url, error.headers["Location"])
                continue
            if error.code in RETRYABLE:
                raise AwayError(
                    f"the host answered {error.code} for {label}",
                    retry_after(error.headers.get("Retry-After")),
                ) from error
            if error.code in (403, 404):
                raise RefusalError(f"{label} is not on the host ({error.code})") from error
            raise RefusalError(f"the host answered {error.code} for {label}") from error
    raise RefusalError(f"{label} was redirected more than {MAX_REDIRECTS} times")


def download(entry: dict[str, Any], target: Path) -> int:
    label = f"{entry['name']} {entry['revision']}"
    temporary = target.with_suffix(".part")
    size = 0
    try:
        with open_at(entry["url"], entry["hosts"], label) as response, open(temporary, "wb") as out:
            promised = response.headers.get("Content-Length")
            if promised is not None and promised.isdigit() and int(promised) > MAX_ARCHIVE_BYTES:
                raise RefusalError(f"{label} is over {MAX_ARCHIVE_BYTES >> 20} MiB")
            while chunk := response.read(CHUNK):
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise RefusalError(f"{label} is over {MAX_ARCHIVE_BYTES >> 20} MiB")
                out.write(chunk)
            if promised is not None and promised.isdigit() and size != int(promised):
                raise AwayError(
                    f"the connection closed after {size} of {promised} bytes of {label}"
                )
    except http.client.HTTPException as error:
        temporary.unlink(missing_ok=True)
        raise AwayError(f"the connection broke while downloading {label}: {error!r}") from error
    except OSError as error:
        temporary.unlink(missing_ok=True)
        if "Tunnel connection failed" in str(error) and "failed: 5" not in str(error):
            raise RefusalError(f"the download of {label} was refused by the proxy") from error
        raise
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    try:
        with zipfile.ZipFile(temporary) as bundle:
            bad = bundle.testzip()
    except (zipfile.BadZipFile, OSError, EOFError) as error:
        temporary.unlink(missing_ok=True)
        raise AwayError(f"{label} ended early: {error}") from error
    if bad is not None:
        temporary.unlink(missing_ok=True)
        raise AwayError(f"{label} has a damaged member {bad}")
    temporary.rename(target)
    return size


def kept(entry: dict[str, Any]) -> bool:
    """Whether the archive of `entry` is already there as a whole zip, put there before the fetch."""
    try:
        with zipfile.ZipFile(archive_path(entry)) as bundle:
            return bundle.testzip() is None
    except (zipfile.BadZipFile, OSError, EOFError):
        return False


def fetch_one(entry: dict[str, Any]) -> int:
    for attempt in range(ATTEMPTS):
        try:
            return download(entry, archive_path(entry))
        except OSError as error:
            if attempt == ATTEMPTS - 1:
                raise
            wait = getattr(error, "wait", 0.0) or 2.0**attempt
            print(f"retrying {entry['name']}: {error}", flush=True)
            time.sleep(wait)
    raise AssertionError("unreachable")


def fetch() -> int:
    total = 0
    reused = 0
    for entry in entries():
        if kept(entry):
            reused += 1
            continue
        try:
            total += fetch_one(entry)
        except RefusalError as error:
            print(f"relay-fetch: refused {error}", file=sys.stderr)
            return REFUSED
        except OSError as error:
            print(f"relay-fetch: {entry['name']} {entry['revision']}: {error}", file=sys.stderr)
            return OUTAGE
    print(f"{len(entries()) - reused} archives downloaded, {total} bytes, {reused} kept")
    return 0


def clean(name: str) -> PurePosixPath:
    if "\\" in name or "\0" in name or name.startswith("/"):
        raise RefusalError(f"the archive path {name!r} is not a plain relative path")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if ".." in parts or not parts:
        raise RefusalError(f"the archive path {name!r} climbs out of the browser")
    return PurePosixPath(*parts)


def unpack(archive: Path, destination: Path, label: str) -> None:
    """Write the files of `archive` under `destination`: no links, nothing outside it, bounded in
    members and bytes."""
    total = 0
    destination.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) > MAX_MEMBERS:
                raise RefusalError(f"{label} has more than {MAX_MEMBERS} files")
            for member in members:
                relative = clean(member.filename)
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise RefusalError(f"{label} holds the link {relative}")
                target = destination.joinpath(*relative.parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total += member.file_size
                if total > MAX_UNPACKED_BYTES:
                    raise RefusalError(
                        f"{label} unpacks to more than {MAX_UNPACKED_BYTES >> 20} MiB"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(
                    target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644
                )
                with bundle.open(member) as source, os.fdopen(descriptor, "wb") as out:
                    written = 0
                    while chunk := source.read(CHUNK):
                        written += len(chunk)
                        if written > member.file_size:
                            raise RefusalError(f"{label}: {relative} is longer than its header")
                        out.write(chunk)
                os.chmod(target, 0o755 if mode & 0o100 else 0o644)
    except (zipfile.BadZipFile, OSError, EOFError) as error:
        raise RefusalError(f"{label}: the archive cannot be unpacked: {error}") from error


def install(root: Path) -> int:
    for entry in entries():
        label = f"{entry['name']} {entry['revision']}"
        place = root / entry["dir"]
        try:
            unpack(archive_path(entry), place, label)
            executable = place / entry["executable"]
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise RefusalError(f"{label} has no runnable {entry['executable']}")
            (place / MARKER).write_bytes(b"")
        except RefusalError as error:
            print(f"relay-install: {error}", file=sys.stderr)
            return 1
    print(f"relay-install: {len(entries())} browsers")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "fetch":
        return fetch()
    if len(argv) >= 3 and argv[1] == "install":
        return install(Path(argv[2]))
    print("usage: deps_browsers_run.py fetch | install MOUNT", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))

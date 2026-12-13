"""Downloads the archives of a Go module list through the proxy and checks each against its go.sum
hash. It runs in the fetch container as /relay/in/fetch.py, so it uses the standard library only."""

import base64
import hashlib
import http.client
import json
import os
import re
import ssl
import stat
import sys
import time
import urllib.parse
import zipfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import local

PROXY = "https://proxy.golang.org"
LIST = "/relay/in/list"
OUT = "/relay/fetched"
WORKERS = 6
ATTEMPTS = 3
TIMEOUT = 60.0
STORE = "https://storage.googleapis.com"
UTF8_FLAG = 0x800
MAX_ARCHIVE = 256 << 20
MAX_UNPACKED = 512 << 20
MAX_MOD = 1 << 20
CHUNK = 1 << 20
INFO = {"Time": "1970-01-01T00:00:00Z"}

MODULE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)+(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)*"
)
VERSION = re.compile(
    r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+incompatible)?"
)
HASH = re.compile(r"h1:[A-Za-z0-9+/]{43}=")
MAX_PATH = 200
MAX_VERSION = 80


class RefusedError(Exception):
    """The lock names something that cannot be used: the owner's to fix."""


class UnreachableError(Exception):
    """The proxy did not answer in time: a retry may succeed."""


def escape(text: str) -> str:
    """The proxy's case-safe form of a path or version: each capital becomes ! and its letter."""
    return "".join("!" + c.lower() if c.isupper() else c for c in text)


def hash1(entries: Iterable[tuple[str, str]]) -> str:
    """The go.sum hash of files given as (name, sha256 hex of the content)."""
    summary = "".join(f"{digest}  {name}\n" for name, digest in sorted(entries))
    return "h1:" + base64.b64encode(hashlib.sha256(summary.encode()).digest()).decode()


def info_text(version: str) -> str:
    """The .info go reads beside a module's files; relay writes it, the proxy's is not trusted."""
    return json.dumps({"Version": version, **INFO})


def mod_hash(data: bytes) -> str:
    return hash1([("go.mod", hashlib.sha256(data).hexdigest())])


def _unsafe(name: str) -> bool:
    parts = name.split("/")
    return name.startswith("/") or "\\" in name or any(p in ("", ".", "..") for p in parts)


def _check_name(module: str, version: str, info: zipfile.ZipInfo, prefix: str) -> str:
    """The name of an entry as Go reads it, or a refusal. Go hashes the raw bytes, so a name
    Python would decode differently, hold a NUL, or a newline cannot be hashed the same way, and Go
    hashes a directory entry as a file."""
    name = info.filename
    shown = name[:80]
    if "\0" in info.orig_filename or "\n" in name:
        raise RefusedError(f"{module} {version} holds a name with a NUL or a newline: {shown!r}")
    if not info.flag_bits & UTF8_FLAG and not name.isascii():
        raise RefusedError(f"{module} {version} holds a non-ASCII name without the UTF-8 flag")
    if name.endswith("/"):
        raise RefusedError(f"{module} {version} holds the directory entry {shown!r}")
    if not name.startswith(prefix) or _unsafe(name):
        raise RefusedError(f"{module} {version} holds the path {shown!r}")
    return name


def zip_hash(path: Path, module: str, version: str) -> str:
    """The go.sum hash of an archive, which is Go's own: the sorted names and the sha256 of each
    file. An archive that unpacks outside its directory, holds a link, a directory entry, a case
    clash, a duplicate, or anything Python and Go would read differently is refused, and so is one
    that cannot be read at all."""
    prefix = f"{module}@{version}/"
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    total = 0
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                name = _check_name(module, version, info, prefix)
                if name.lower() in seen:
                    raise RefusedError(
                        f"{module} {version} holds {name[:80]!r} twice or in two cases"
                    )
                seen.add(name.lower())
                mode = info.external_attr >> 16
                if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                    raise RefusedError(
                        f"{module} {version} holds a link or special file {name[:80]!r}"
                    )
                total += info.file_size
                if total > MAX_UNPACKED:
                    raise RefusedError(
                        f"{module} {version} unpacks to more than {MAX_UNPACKED >> 20} MiB"
                    )
                digest, size = hashlib.sha256(), 0
                with archive.open(info) as member:
                    while chunk := member.read(CHUNK):
                        size += len(chunk)
                        if size > info.file_size:
                            break
                        digest.update(chunk)
                if size != info.file_size:
                    raise RefusedError(f"{module} {version} holds {name[:80]!r} with a wrong size")
                entries.append((name, digest.hexdigest()))
    except RefusedError:
        raise
    except zipfile.BadZipFile as error:
        raise RefusedError(f"{module} {version} is not a zip archive: {error}") from error
    except Exception as error:
        raise RefusedError(
            f"{module} {version} cannot be read as a zip archive: {type(error).__name__}: "
            f"{str(error)[:80]}"
        ) from error
    return hash1(entries)


class Client:
    """One connection per host and thread, through the proxy's CONNECT tunnel when HTTPS_PROXY is
    set."""

    def __init__(self, base: str, store: str = STORE) -> None:
        self.base = base
        self.store = store
        self._local = local()

    def _open(self, scheme: str, host: str) -> http.client.HTTPConnection:
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if scheme == "http":
            return http.client.HTTPConnection(host, timeout=TIMEOUT)
        context = ssl.create_default_context()
        if not proxy:
            return http.client.HTTPSConnection(host, timeout=TIMEOUT, context=context)
        parts = urllib.parse.urlsplit(proxy)
        connection = http.client.HTTPSConnection(
            parts.hostname or "", parts.port or 80, timeout=TIMEOUT, context=context
        )
        name, _, port = host.partition(":")
        connection.set_tunnel(name, int(port or 443))
        return connection

    def _connection(self, scheme: str, host: str) -> http.client.HTTPConnection:
        cached = self._local.__dict__.setdefault("open", {})
        if (scheme, host) not in cached:
            cached[(scheme, host)] = self._open(scheme, host)
        return cached[(scheme, host)]  # type: ignore[no-any-return]

    def _drop(self, scheme: str, host: str) -> None:
        connection = self._local.__dict__.setdefault("open", {}).pop((scheme, host), None)
        if connection is not None:
            connection.close()

    def _get(self, url: str) -> http.client.HTTPResponse:
        parts = urllib.parse.urlsplit(url)
        where = parts.path + (f"?{parts.query}" if parts.query else "")
        connection = self._connection(parts.scheme, parts.netloc)
        connection.request("GET", where, headers={"User-Agent": "relay-deps"})
        return connection.getresponse()

    def _store_url(self, url: str, location: str, what: str) -> str:
        """The one redirect that is followed: from the proxy to the archive store."""
        target = urllib.parse.urlsplit(urllib.parse.urljoin(url, location))
        came = urllib.parse.urlsplit(url).netloc
        store = urllib.parse.urlsplit(self.store)
        if came != urllib.parse.urlsplit(self.base).netloc or (target.scheme, target.netloc) != (
            store.scheme,
            store.netloc,
        ):
            raise RefusedError(
                f"{what} is redirected to {target.scheme}://{target.netloc[:60]}, "
                "which is not allowed"
            )
        return target.geturl()

    def download(self, path: str, dest: Path, limit: int, what: str) -> None:
        """Save `path` on the proxy to `dest`, at most `limit` bytes; `what` names it in errors."""
        url = self.base + path
        last = ""
        for attempt in range(ATTEMPTS):
            pause = 1.0 + attempt
            try:
                response = self._get(url)
                if response.status in (301, 302, 303, 307, 308):
                    response.read()
                    url = self._store_url(url, response.getheader("Location") or "", what)
                    response = self._get(url)
                    if response.status in (301, 302, 303, 307, 308):
                        raise RefusedError(f"{what} is redirected twice")
                if response.status in (404, 410):
                    response.read()
                    host = urllib.parse.urlsplit(self.base).netloc
                    raise RefusedError(
                        f"{what} is not on {host}: relay fetches public modules only"
                    )
                if response.status == 200:
                    size = 0
                    with dest.open("wb") as handle:
                        while chunk := response.read(CHUNK):
                            size += len(chunk)
                            if size > limit:
                                raise RefusedError(f"{what} is over {limit >> 20} MiB")
                            handle.write(chunk)
                    return
                response.read()
                last = f"status {response.status}"
                retry = response.getheader("Retry-After") or ""
                if retry.isdigit():
                    pause = min(float(retry), 20.0)
            except (OSError, http.client.HTTPException) as error:
                if "Tunnel connection failed: 403" in str(error):
                    host = urllib.parse.urlsplit(url).netloc
                    raise RefusedError(
                        f"{what} is served from {host}, which the proxy refused"
                    ) from error
                last = f"{type(error).__name__}: {error}"
            for known in {url, self.base}:
                parts = urllib.parse.urlsplit(known)
                self._drop(parts.scheme, parts.netloc)
            url = self.base + path
            time.sleep(pause)
        raise UnreachableError(f"{what}: {last}")


def _place(client: Client, line: str) -> int:
    module, version, zip_sum, mod_sum = line.split()
    folder = Path(OUT, escape(module), "@v")
    folder.mkdir(parents=True, exist_ok=True)
    name = escape(version)
    base = f"/{escape(module)}/@v/{name}"
    part = folder / f"{name}.part"
    client.download(f"{base}.mod", part, MAX_MOD, f"{module} {version}")
    if mod_hash(part.read_bytes()) != mod_sum:
        raise RefusedError(f"{module} {version}: the go.mod does not match go.sum")
    part.replace(folder / f"{name}.mod")
    (folder / f"{name}.info").write_text(info_text(version), encoding="utf-8")
    size = (folder / f"{name}.mod").stat().st_size
    if zip_sum != "-":
        client.download(f"{base}.zip", part, MAX_ARCHIVE, f"{module} {version}")
        if zip_hash(part, module, version) != zip_sum:
            raise RefusedError(f"{module} {version}: the archive does not match go.sum")
        size += part.stat().st_size
        part.replace(folder / f"{name}.zip")
    return size


def run(lines: list[str], base: str = PROXY, store: str = STORE) -> int:
    """Fetch every line; return the bytes kept."""
    client = Client(base, store)
    with ThreadPoolExecutor(WORKERS) as pool:
        try:
            return sum(pool.map(lambda line: _place(client, line), lines))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise


def main() -> int:
    lines = Path(LIST).read_text(encoding="utf-8").splitlines()
    for line in lines:
        fields = line.split()
        ok = len(fields) == 4 and MODULE.fullmatch(fields[0]) and VERSION.fullmatch(fields[1])
        if not ok or not all(f == "-" or HASH.fullmatch(f) for f in fields[2:]):
            print(f"relay-fetch: bad-list {line[:80]}")
            return 3
    start = time.monotonic()
    try:
        size = run(
            lines, os.environ.get("RELAY_GO_PROXY", PROXY), os.environ.get("RELAY_GO_STORE", STORE)
        )
    except RefusedError as error:
        print(f"relay-fetch: refused {error}")
        return 3
    except UnreachableError as error:
        print(f"relay-fetch: unreachable {error}")
        return 4
    print(
        f"relay-fetch: ok modules={len(lines)} bytes={size} seconds={time.monotonic() - start:.1f}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

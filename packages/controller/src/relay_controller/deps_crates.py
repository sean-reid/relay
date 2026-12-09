"""Download and unpack crates inside a container that has only the standard library.

Run as `python -I deps_crates.py fetch LIST DIR` with a network, then as
`python -I deps_crates.py unpack LIST DIR OUT` without one. LIST has one `name version
sha256:hash` per line. The controller reads this file's text and sends it into the container, so
it imports nothing from relay. A fetch exits 3 after a line `relay-fetch: refused ...` for a crate
the author must change, and 4 after `relay-fetch: ...` for an outage.
"""

import concurrent.futures
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import ssl
import sys
import tarfile
import time
import unicodedata
import urllib.error
import urllib.request

BASE = "https://static.crates.io/crates"
REFUSED = 3
OUTAGE = 4
MAX_WAIT = 30
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
VERSION = re.compile(
    r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}(?:-[0-9A-Za-z.-]{1,64})?(?:\+[0-9A-Za-z.-]{1,64})?"
)
SHA = re.compile(r"sha256:([0-9a-f]{64})")
CHECKSUM_FILE = ".cargo-checksum.json"
MAX_CRATE_BYTES = 128 << 20
MAX_UNPACKED_BYTES = 512 << 20
MAX_MEMBERS = 50_000
WORKERS = 6
ATTEMPTS = 3
TIMEOUT = 30
CHUNK = 1 << 16


class CrateError(Exception):
    """A crate cannot be used; the message names it."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl}", headers, fp)


def read_list(path: str) -> list[tuple[str, str, str]]:
    found = []
    with open(path, encoding="utf-8") as handle:
        for line in handle.read().splitlines():
            name, version, digest = line.split(" ")
            hashed = SHA.fullmatch(digest)
            if not (NAME.fullmatch(name) and VERSION.fullmatch(version) and hashed):
                raise CrateError(f"{line!r} is not a crate, a version and a sha256")
            found.append((name, version, hashed[1]))
    return found


def crate_file(name: str, version: str) -> str:
    return f"{name}-{version}.crate"


class OutageError(Exception):
    """The registry or the network was away."""


def _wait(error: urllib.error.HTTPError, attempt: int) -> float:
    asked = error.headers.get("Retry-After", "") if error.headers else ""
    return min(float(asked), MAX_WAIT) if asked.isdigit() else 3.0 * attempt


def _download(name: str, version: str, digest: str, out: str) -> None:
    base = os.environ.get("RELAY_CRATES_URL", BASE)
    url = f"{base}/{name}/{crate_file(name, version)}"
    cafile = os.environ.get("RELAY_CRATES_CA")
    context = ssl.create_default_context(cafile=cafile)
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
    last, pause = "", 0.0
    for attempt in range(ATTEMPTS):
        time.sleep(pause)
        request = urllib.request.Request(url, headers={"User-Agent": "relay-deps"})
        try:
            with opener.open(request, timeout=TIMEOUT) as reply:
                hasher, size = hashlib.sha256(), 0
                target = os.path.join(out, crate_file(name, version))
                with open(target + ".part", "wb") as handle:
                    while chunk := reply.read(CHUNK):
                        size += len(chunk)
                        if size > MAX_CRATE_BYTES:
                            raise CrateError(
                                f"{name} {version} is over {MAX_CRATE_BYTES >> 20} MiB"
                            )
                        hasher.update(chunk)
                        handle.write(chunk)
                declared = reply.headers.get("Content-Length", "")
                if declared.isdigit() and size != int(declared):
                    raise OSError(f"the body ended after {size} of {declared} bytes")
            if hasher.hexdigest() != digest:
                os.unlink(target + ".part")
                raise CrateError(f"{name} {version} does not match the checksum in Cargo.lock")
            os.rename(target + ".part", target)
            return
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise CrateError(f"{name} {version} is not on crates.io") from error
            if error.code < 500 and error.code not in (408, 429):
                raise CrateError(f"{name} {version} was answered {error.code}") from error
            last, pause = f"HTTP error {error.code} for {name} {version}", _wait(error, attempt + 1)
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as error:
            if "Tunnel connection failed: 403" in str(error):
                raise CrateError(
                    f"{name} {version} is served from a host the proxy refused"
                ) from error
            last, pause = f"{name} {version} could not be reached: {error}", 3.0 * (attempt + 1)
    raise OutageError(last)


def fetch(listing: str, out: str) -> int:
    refused: list[str] = []
    outages: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        jobs = [pool.submit(_download, n, v, d, out) for n, v, d in read_list(listing)]
        for job in jobs:
            try:
                job.result()
            except CrateError as error:
                refused.append(str(error))
            except OutageError as error:
                outages.append(str(error))
    if refused:
        print(f"relay-fetch: refused {refused[0]}", file=sys.stderr)
        return REFUSED
    if outages:
        print(f"relay-fetch: {outages[0]}", file=sys.stderr)
        return OUTAGE
    return 0


def _clean(path: str, root: str) -> str:
    """The member's path below the crate's own directory."""
    if "\\" in path or any(ord(c) < 32 for c in path) or path.startswith("/"):
        raise CrateError(f"the entry {path!r} has a path that is not allowed")
    parts = path.rstrip("/").split("/")
    if parts[0] != root or any(p in ("", ".", "..") for p in parts):
        raise CrateError(f"the entry {path!r} is outside {root}/")
    return "/".join(parts[1:])


def _claim(seen: dict[str, tuple[str, str]], rel: str, kind: str, who: str) -> None:
    """Record `rel` and the directories above it, refusing a name used twice, a name that differs
    from another only in case or Unicode form, and anything below a file."""
    parts = rel.split("/")
    for depth in range(1, len(parts) + 1):
        path = "/".join(parts[:depth])
        want = kind if depth == len(parts) else "d"
        key = unicodedata.normalize("NFC", path).casefold()
        have = seen.get(key)
        if have is None:
            seen[key] = (want, path)
        elif have[1] != path or "f" in (have[0], want):
            raise CrateError(f"{who} has two entries named {path!r} or alike")


def unpack(archive: str, name: str, version: str, digest: str, out: str) -> None:
    """Unpack the crate into `out/name-version` and write the checksum file cargo reads."""
    with open(archive, "rb") as handle:
        data = handle.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise CrateError(f"{name} {version} does not match the checksum in Cargo.lock")
    root = f"{name}-{version}"
    base = os.path.join(out, root)
    os.mkdir(base)
    seen: dict[str, tuple[str, str]] = {}
    hashes: dict[str, str] = {}
    total = count = 0
    try:
        with (
            gzip.GzipFile(fileobj=io.BytesIO(data)) as stream,
            tarfile.open(fileobj=stream, mode="r|") as tar,
        ):
            for member in tar:
                count += 1
                if count > MAX_MEMBERS:
                    raise CrateError(f"{name} {version} has over {MAX_MEMBERS} entries")
                if member.issparse():
                    raise CrateError(f"{name} {version} has the sparse entry {member.name!r}")
                try:
                    member.name.encode("utf-8")
                except UnicodeEncodeError:
                    raise CrateError(
                        f"{name} {version} has an entry whose name is not valid UTF-8"
                    ) from None
                if member.isdir():
                    rel = _clean(member.name, root)
                    kind = "d"
                elif member.isreg():
                    rel = _clean(member.name, root)
                    kind = "f"
                else:
                    raise CrateError(f"{name} {version} has {member.name!r}, which is not a file")
                if not rel:
                    continue
                if kind == "f" and rel == CHECKSUM_FILE:
                    raise CrateError(f"{name} {version} carries its own {CHECKSUM_FILE}")
                _claim(seen, rel, kind, f"{name} {version}")
                target = os.path.join(base, rel)
                if kind == "d":
                    os.makedirs(target, mode=0o755, exist_ok=True)
                    continue
                if member.size > MAX_UNPACKED_BYTES - total:
                    raise CrateError(
                        f"{name} {version} unpacks to over {MAX_UNPACKED_BYTES >> 20} MiB"
                    )
                os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
                mode = 0o755 if member.mode & 0o100 else 0o644
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                source, hasher = tar.extractfile(member), hashlib.sha256()
                assert source is not None
                descriptor = os.open(target, flags, mode)
                with os.fdopen(descriptor, "wb") as sink:
                    while chunk := source.read(CHUNK):
                        total += len(chunk)
                        if total > MAX_UNPACKED_BYTES:
                            raise CrateError(
                                f"{name} {version} unpacks to over {MAX_UNPACKED_BYTES >> 20} MiB"
                            )
                        hasher.update(chunk)
                        sink.write(chunk)
                hashes[rel] = hasher.hexdigest()
    except (tarfile.TarError, OSError, EOFError) as error:
        if isinstance(error, FileExistsError):
            raise CrateError(f"{name} {version} has two entries with one name") from error
        raise CrateError(f"{name} {version} is not a readable crate: {error}") from error
    if not any(path == "Cargo.toml" for path in hashes):
        raise CrateError(f"{name} {version} has no Cargo.toml")
    body = json.dumps({"files": hashes, "package": digest}, sort_keys=True, separators=(",", ":"))
    with open(os.path.join(base, CHECKSUM_FILE), "w", encoding="utf-8") as handle:
        handle.write(body)


def install(listing: str, crates: str, mount: str) -> int:
    vendor = os.path.join(mount, "vendor")
    os.mkdir(vendor)
    try:
        for name, version, digest in read_list(listing):
            unpack(os.path.join(crates, crate_file(name, version)), name, version, digest, vendor)
    except CrateError as error:
        print(error, file=sys.stderr)
        return 1
    config = (
        "[source.crates-io]\n"
        'replace-with = "relay-vendor"\n\n'
        "[source.relay-vendor]\n"
        f'directory = "{vendor}"\n'
    )
    with open(os.path.join(mount, "config.toml"), "w", encoding="utf-8") as handle:
        handle.write(config)
    return 0


if __name__ == "__main__":
    action, *rest = sys.argv[1:]
    try:
        sys.exit(fetch(*rest) if action == "fetch" else install(*rest))
    except CrateError as problem:
        print(problem, file=sys.stderr)
        sys.exit(1)

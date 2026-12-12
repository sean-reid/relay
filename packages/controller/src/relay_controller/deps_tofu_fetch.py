"""Download provider packages inside a container that has only the standard library.

Run as `python -I deps_tofu_fetch.py LIST DIR` with a network. LIST has one `address version
hashes` per line. Each package goes to DIR/host/namespace/type/terraform-provider-type_version_
os_arch.zip for the platform this container runs on, the layout of a packed filesystem mirror. The
controller reads this file's text and sends it into the container, so it imports nothing from
relay. It exits 3 after a line `relay-fetch: refused ...` for a provider the author must change,
and 4 after `relay-fetch: ...` for an outage.
"""

import hashlib
import http.client
import json
import os
import platform
import re
import sys
import time
import urllib.error
import urllib.request

REFUSED = 3
OUTAGE = 4
ADDRESS = re.compile(r"([a-z0-9.-]{1,253})/([A-Za-z0-9_-]{1,64})/([a-z0-9_-]{1,64})")
VERSION = re.compile(r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}(?:-[0-9A-Za-z.-]{1,64})?")
ARCHITECTURES = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
MAX_PACKAGE_BYTES = 640 << 20
MAX_WAIT = 30
ATTEMPTS = 3
TIMEOUT = 30
CHUNK = 1 << 16


class ProviderError(Exception):
    """A provider cannot be used; the message names it."""


class OutageError(Exception):
    """The registry or the network was away."""


def package_name(kind: str, version: str, arch: str) -> str:
    return f"terraform-provider-{kind}_{version}_linux_{arch}.zip"


def read_list(path: str) -> list[tuple[str, str]]:
    found = []
    with open(path, encoding="utf-8") as handle:
        for line in handle.read().splitlines():
            address, version, _ = line.split(" ")
            if not (ADDRESS.fullmatch(address) and VERSION.fullmatch(version)):
                raise ProviderError(f"{line!r} is not a provider address and a version")
            found.append((address, version))
    return found


def _wait(error: urllib.error.HTTPError, attempt: int) -> float:
    asked = error.headers.get("Retry-After", "") if error.headers else ""
    return min(float(asked), MAX_WAIT) if asked.isdigit() else 3.0 * attempt


def _get(url: str, who: str, limit: int) -> bytes:
    if not url.startswith("https://"):
        raise ProviderError(f"{who} is served from {url}, which is not https")
    last, pause = "", 0.0
    for attempt in range(ATTEMPTS):
        time.sleep(pause)
        request = urllib.request.Request(url, headers={"User-Agent": "relay-deps"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as reply:
                body = bytearray()
                while chunk := reply.read(CHUNK):
                    body += chunk
                    if len(body) > limit:
                        raise ProviderError(f"{who} is over {limit >> 20} MiB")
                declared = reply.headers.get("Content-Length", "")
                if declared.isdigit() and len(body) != int(declared):
                    raise OSError(f"the body ended after {len(body)} of {declared} bytes")
                return bytes(body)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 404):
                raise ProviderError(f"{who} was answered {error.code} by {url}") from error
            last, pause = f"HTTP error {error.code} for {who}", _wait(error, attempt + 1)
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as error:
            if "Tunnel connection failed: 403" in str(error):
                raise ProviderError(f"{who} is served from a host the proxy refused") from error
            last, pause = f"{who} could not be reached: {error}", 3.0 * (attempt + 1)
    raise OutageError(last)


def fetch_one(address: str, version: str, arch: str, out: str) -> None:
    host, namespace, kind = address.split("/")
    who = f"{address} {version}"
    base = f"https://{host}/v1/providers/{namespace}/{kind}/{version}/download/linux/{arch}"
    answer = json.loads(_get(base, who, 1 << 20))
    url, shasum = answer.get("download_url"), answer.get("shasum")
    if not isinstance(url, str) or not isinstance(shasum, str):
        raise ProviderError(f"the registry gave no package for {who} on linux_{arch}")
    data = _get(url, who, MAX_PACKAGE_BYTES)
    if hashlib.sha256(data).hexdigest() != shasum:
        raise ProviderError(f"{who} does not match the checksum its registry gave")
    folder = os.path.join(out, host, namespace, kind)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, package_name(kind, version, arch)), "wb") as handle:
        handle.write(data)


def fetch(listing: str, out: str) -> int:
    arch = ARCHITECTURES.get(platform.machine())
    if arch is None:
        print(f"relay-fetch: refused {platform.machine()} is not a platform tofu supports")
        return REFUSED
    for address, version in read_list(listing):
        try:
            fetch_one(address, version, arch, out)
        except ProviderError as error:
            print(f"relay-fetch: refused {error}", file=sys.stderr)
            return REFUSED
        except OutageError as error:
            print(f"relay-fetch: {error}", file=sys.stderr)
            return OUTAGE
    return 0


if __name__ == "__main__":
    sys.exit(fetch(sys.argv[1], sys.argv[2]))

"""A local stand-in for the OpenTofu registry and the hosts it sends package downloads to, over
TLS, for the fetch container to reach through the proxy."""

import hashlib
import http.server
import ssl
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from relay_controller.deps_proxy import Egress
from relay_controller.deps_tofu import HOSTS

REGISTRY = "registry.opentofu.org"
GITHUB = "github.com"
ASSETS = "release-assets.githubusercontent.com"
STRANGER = "evil.test"


@dataclass
class Registry:
    port: int
    cert: Path
    served: list[str]
    package: bytes
    shasum: str | None = None
    redirect_to: str = ASSETS
    relative: bool = False
    extra: dict[str, bytes] = field(default_factory=dict)

    def egress(self) -> Egress:
        """An egress whose proxy sends every allowed host to this server, and a fetch that trusts it."""

        async def resolve(host: str, port: int) -> list[str]:
            return ["127.0.0.1"]

        return Egress(
            hosts=HOSTS,
            port=self.port,
            resolve=resolve,
            permit=lambda _: True,
            extra_env={"SSL_CERT_FILE": "/relay/egress/ca.pem", "RELAY_TOFU_PORT": str(self.port)},
            files={"ca.pem": self.cert},
        )


def _certificate(directory: Path) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    cert, key = directory / "cert.pem", directory / "key.pem"
    names = ",".join(f"DNS:{name}" for name in (REGISTRY, GITHUB, ASSETS, STRANGER))
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={REGISTRY}",
            "-addext", f"subjectAltName={names}",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return cert, key


@contextmanager
def registry(directory: Path, package: bytes, shasum: str | None = None) -> Iterator[Registry]:
    """Serve `package` as hashicorp/null 3.3.2 for linux arm64 and amd64: the registry answers with
    a download URL on a second host, which redirects to a third that holds the bytes."""
    cert, key = _certificate(directory)
    state = Registry(0, cert, [], package, shasum)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            host = self.headers.get("Host", "").split(":")[0]
            state.served.append(f"{host}{self.path}")
            parts = [part for part in self.path.split("/") if part]
            if host == REGISTRY and parts[:3] == ["v1", "providers", "hashicorp"]:
                arch = parts[-1]
                name = f"terraform-provider-null_3.3.2_linux_{arch}.zip"
                url = (
                    f"/files/{name}"
                    if state.relative
                    else f"https://{GITHUB}:{state.port}/opentofu/releases/download/v3.3.2/{name}"
                )
                digest = state.shasum or hashlib.sha256(state.package).hexdigest()
                body = f'{{"download_url": "{url}", "shasum": "{digest}"}}'.encode()
                self._send(body, "application/json")
            elif host == GITHUB:
                self.send_response(302)
                name = parts[-1]
                self.send_header(
                    "Location", f"https://{state.redirect_to}:{state.port}/blob/{name}"
                )
                self.end_headers()
            elif (host == ASSETS and parts[:1] == ["blob"]) or (
                host == REGISTRY and parts[:1] == ["files"]
            ):
                self._send(state.package, "application/octet-stream")
            else:
                self.send_response(404)
                self.end_headers()

        def _send(self, data: bytes, kind: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    class Server(http.server.ThreadingHTTPServer):
        def process_request_thread(self, request, client_address) -> None:  # type: ignore[no-untyped-def]
            try:
                request = context.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError):
                request.close()
                return
            super().process_request_thread(request, client_address)

    server = Server(("127.0.0.1", 0), Handler)
    state.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()

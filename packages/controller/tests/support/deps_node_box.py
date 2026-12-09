"""A cache, the node sandbox and a local HTTPS registry wired together, for the tests that use
real containers: the proxy, the gateway, the fetch, the install and the sandbox are the real ones."""

import http.server
import ssl
import subprocess
import threading
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from deps_node_support import REGISTRY, lock, locked, package_tar
from deps_support import MapSource

from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies
from relay_controller.deps_node import NODE
from relay_controller.deps_proxy import Egress
from relay_controller.deps_types import Installed, Resolved, Step
from relay_controller.environments import Sandboxes

ENV = "node@26"
HOST = "registry.npmjs.org"


@dataclass
class Registry:
    port: int
    cert: Path
    served: list[str]
    tarballs: dict[str, bytes]
    swapped: dict[str, bytes] = field(default_factory=dict)

    def egress(self) -> Egress:
        """An egress whose proxy sends the registry's name to this server, trusted through the
        certificate the fetch container is given."""

        async def resolve(host: str, port: int) -> list[str]:
            return ["127.0.0.1"]

        return Egress(
            hosts=(HOST,),
            port=self.port,
            resolve=resolve,
            permit=lambda _: True,
            extra_env={"SSL_CERT_FILE": "/relay/egress/ca.pem"},
            files={"ca.pem": self.cert},
        )


def _certificate(directory: Path) -> tuple[Path, Path]:
    cert, key = directory / "registry.pem", directory / "registry.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={HOST}",
            "-addext", f"subjectAltName=DNS:{HOST}",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return cert, key


@contextmanager
def registry(directory: Path, tarballs: Mapping[str, bytes]) -> Iterator[Registry]:
    """Serve `tarballs`, URL path to bytes, over TLS on a free port of this machine."""
    cert, key = _certificate(directory)
    served: list[str] = []
    found = Registry(0, cert, served, dict(tarballs))

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            served.append(self.path)
            body = found.swapped.get(self.path, found.tarballs.get(self.path))
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    found.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield found
    finally:
        server.shutdown()
        server.server_close()


@dataclass
class Box:
    root: Path
    deps: Dependencies
    served: Registry | None
    sandboxes: Sandboxes

    def prepare(
        self, files: Mapping[str, bytes], directories: tuple[str, ...] = ()
    ) -> AbstractContextManager[dict[str, Installed]]:
        return self.deps.prepare(self.sandboxes, MapSource(files, directories), [ENV])

    def sandbox(self, installed: Installed | None) -> DockerSandbox:
        found = self.sandboxes.get(ENV)
        return found if installed is None else found.with_dependencies(installed)

    def attempt(self, installed: Installed | None, script: str, tree: Path) -> str:
        """The log of `sh -c script` as an attempt runs it: setup, then the command."""
        out = self.root / "out"
        out.mkdir(exist_ok=True)
        log = self.root / "attempt.log"
        self.sandbox(installed).run(
            ["sh", "-c", script],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=300,
            log=log,
        )
        return log.read_text()

    def check(self, installed: Installed | None, script: str, tree: Path) -> str:
        """The log of `sh -c script` as a check runs it: setup in the tree, then the command."""
        sandbox = self.sandbox(installed)
        sandbox.set_up(tree)
        log = self.root / "check.log"
        sandbox.run_in_place(["sh", "-c", script], tree, env={}, timeout_seconds=300, log=log)
        return log.read_text()


def ported(port: int) -> object:
    """The fetch of the node ecosystem with the registry's port in each URL, which is how the
    stand-in is reached: the list, the program and the proxy are the real ones."""

    def fetch(resolved: Resolved) -> Step:
        text = resolved.text.replace(f"https://{HOST}/", f"https://{HOST}:{port}/")
        return NODE.fetch(Resolved(text, resolved.names, resolved.digest))

    return fetch


@contextmanager
def box(root: Path, tarballs: Mapping[str, bytes]) -> Iterator[Box]:
    with registry(root, tarballs) as served:
        ecosystem = replace(NODE, fetch=ported(served.port))  # type: ignore[arg-type]
        deps = Dependencies(root / "cache", (ecosystem,), {"node": served.egress()})
        yield Box(root, deps, served, Sandboxes())


@contextmanager
def real_box(root: Path) -> Iterator[Box]:
    """The same, against the real registry through the real proxy."""
    yield Box(root, Dependencies(root / "cache", (NODE,)), None, Sandboxes())


def project(
    packages: Mapping[str, Mapping[str, object]],
    root: Mapping[str, object] | None = None,
    **more: bytes,
) -> dict[str, bytes]:
    """The source files of a project: package.json and the lock, which both hold `root`."""
    import json

    manifest = json.dumps({"name": "app", "version": "1.0.0", **(root or {})}).encode()
    return {
        "package.json": manifest,
        "package-lock.json": lock(dict(packages), dict(root or {})),
        **more,
    }


def served(name: str, version: str, files: Mapping[str, bytes], **modes: int) -> tuple[str, bytes]:
    """The URL path and the tarball of a registry package."""
    bare = name.rsplit("/", 1)[-1]
    return f"/{name}/-/{bare}-{version}.tgz", package_tar(dict(files), **modes)


def entry(name: str, version: str, data: bytes, **more: object) -> dict[str, object]:
    return locked(name, version, data, **more)


__all__ = ["ENV", "REGISTRY", "Box", "Registry", "box", "entry", "project", "real_box", "served"]

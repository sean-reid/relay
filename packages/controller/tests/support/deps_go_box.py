"""A cache, the Go sandbox and a stand-in module proxy wired together, for the tests that use real
containers: modules to serve, source files that require them, and runs in the Go image."""

import hashlib
import http.server
import io
import ssl
import subprocess
import threading
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from deps_git import commit_source

from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies
from relay_controller.deps_go import GO
from relay_controller.deps_go_fetch import escape, hash1, mod_hash
from relay_controller.deps_proxy import Egress
from relay_controller.deps_types import Installed
from relay_controller.environments import Sandboxes

ENV = "go@1.27"
PROXY_HOST, STORE_HOST = "goproxy.test", "store.test"
LABELS = {"deps-probe": "go"}


@dataclass(frozen=True)
class Mod:
    """A module version the stand-in proxy can serve: its path, version and source files."""

    path: str
    version: str
    files: Mapping[str, str] = field(default_factory=dict)
    extra: Mapping[str, bytes] = field(default_factory=dict)

    @property
    def go_mod(self) -> bytes:
        return f"module {self.path}\n\ngo 1.21\n".encode()

    def members(self) -> list[tuple[str, bytes]]:
        prefix = f"{self.path}@{self.version}/"
        found = {"go.mod": self.go_mod.decode(), **self.files}
        return [(prefix + name, text.encode()) for name, text in found.items()] + list(
            self.extra.items()
        )

    def archive(self) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for name, data in self.members():
                z.writestr(name, data)
        return out.getvalue()

    def sums(self) -> str:
        zipped = hash1([(n, hashlib.sha256(d).hexdigest()) for n, d in self.members()])
        return (
            f"{self.path} {self.version} {zipped}\n"
            f"{self.path} {self.version}/go.mod {mod_hash(self.go_mod)}\n"
        )

    def route(self, extension: str) -> str:
        return f"/{escape(self.path)}/@v/{escape(self.version)}.{extension}"


def library(name: str = "lib", version: str = "v1.0.0", value: str | None = None) -> Mod:
    return Mod(
        f"example.com/{name}",
        version,
        {f"{name}.go": f'package {name}\n\nconst Value = "{value or name}"\n'},
    )


@dataclass
class GoProxy:
    port: int
    cert: Path
    served: list[str]
    altered: dict[str, bytes]
    redirected: set[str]

    def egress(self, hosts: Sequence[str] = (PROXY_HOST, STORE_HOST)) -> Egress:
        """An egress whose proxy sends both test names to this server, and a fetch that trusts it."""
        return Egress(
            hosts=tuple(hosts),
            port=self.port,
            resolve=_resolver("127.0.0.1"),
            permit=lambda _: True,
            extra_env={
                "RELAY_GO_PROXY": f"https://{PROXY_HOST}:{self.port}",
                "RELAY_GO_STORE": f"https://{STORE_HOST}:{self.port}",
                "SSL_CERT_FILE": "/relay/egress/ca.pem",
            },
            files={"ca.pem": self.cert},
        )


def _certificate(directory: Path) -> tuple[Path, Path]:
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={PROXY_HOST}",
            "-addext", f"subjectAltName=DNS:{PROXY_HOST},DNS:{STORE_HOST}",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return cert, key


def _resolver(address: str):  # type: ignore[no-untyped-def]
    async def resolve(host: str, port: int) -> list[str]:
        return [address]

    return resolve


@contextmanager
def goproxy(directory: Path, mods: Sequence[Mod]) -> Iterator[GoProxy]:
    """Serve the .mod and .zip of `mods` the way proxy.golang.org lays them out."""
    cert, key = _certificate(directory)
    routes = {}
    for mod in mods:
        routes[mod.route("mod")] = mod.go_mod
        routes[mod.route("zip")] = mod.archive()
    state = GoProxy(0, cert, [], {}, set())

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            state.served.append(f"{self.headers.get('Host', '').split(':')[0]}{self.path}")
            body = state.altered.get(self.path, routes.get(self.path))
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            if self.path in state.redirected and self.headers.get("Host", "").startswith(
                PROXY_HOST
            ):
                self.send_response(302)
                self.send_header("Location", f"https://{STORE_HOST}:{state.port}{self.path}")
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
    state.port = server.server_port
    thread = threading.Thread(target=lambda: server.serve_forever(0.05), daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def source(
    requires: Sequence[Mod], extra: str = "", go: str = "1.27", name: str = "app"
) -> dict[str, bytes]:
    """The files of a module that requires `requires`: go.mod, go.sum and a package that imports
    the first of them and a test that checks what it says."""
    lines = "".join(f"\t{m.path} {m.version}\n" for m in requires)
    files = {
        "go.mod": f"module example.test/{name}\n\ngo {go}\n\nrequire (\n{lines})\n{extra}".encode(),
        "go.sum": "".join(m.sums() for m in requires).encode(),
    }
    if requires:
        first = requires[0]
        short = first.path.rsplit("/", 1)[1]
        files["app.go"] = (
            f'package app\n\nimport "{first.path}"\n\nconst V = {short}.Value\n'.encode()
        )
        files["app_test.go"] = (
            f'package app\n\nimport "testing"\n\nfunc TestV(t *testing.T) {{\n'
            f'\tif V != "{short}" {{\n\t\tt.Fatal(V)\n\t}}\n}}\n'.encode()
        )
    return files


@dataclass
class Box:
    root: Path
    deps: Dependencies
    proxy: GoProxy
    sandboxes: Sandboxes

    def prepare(
        self, files: Mapping[str, bytes], directories: tuple[str, ...] = ()
    ) -> AbstractContextManager[dict[str, Installed]]:
        return self.deps.prepare(self.sandboxes, commit_source(files, directories), [ENV])

    def another(self) -> Dependencies:
        """A second user of the same cache, as another process would be."""
        return Dependencies(self.root / "cache", egress={"go": self.proxy.egress()})

    def tree(self, files: Mapping[str, bytes], name: str = "tree") -> Path:
        """A directory holding `files`, as an attempt's tree."""
        found = self.root / name
        for path, data in files.items():
            (found / path).parent.mkdir(parents=True, exist_ok=True)
            (found / path).write_bytes(data)
        return found

    def run(self, installed: Installed | None, script: str, tree: Path) -> str:
        """The log of `sh -c script` in the Go sandbox over `tree`, with `installed` mounted."""
        sandbox: DockerSandbox = self.sandboxes.get(ENV)
        if installed is not None:
            sandbox = sandbox.with_dependencies(installed)
        out = self.root / "out"
        out.mkdir(exist_ok=True)
        log = self.root / "run.log"
        sandbox.run(
            ["sh", "-c", script],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=300,
            log=log,
        )
        return log.read_text(errors="replace")


@contextmanager
def box(root: Path, mods: Sequence[Mod]) -> Iterator[Box]:
    with goproxy(root, mods) as served:
        deps = Dependencies(root / "cache", (GO,), egress={"go": served.egress()})
        yield Box(root, deps, served, Sandboxes(labels=LABELS))

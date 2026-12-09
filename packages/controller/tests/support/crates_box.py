"""A stand-in for static.crates.io, small crates cargo can build, and the project files that lock
them, for the tests that run the rust ecosystem in real containers."""

import hashlib
import http.server
import io
import ssl
import subprocess
import tarfile
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from deps_support import MapSource

from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies
from relay_controller.deps_proxy import Egress
from relay_controller.deps_types import Installed
from relay_controller.environments import Sandboxes

ENV = "rust@1.100"
HOST = "static.test"
INDEX = "registry+https://github.com/rust-lang/crates.io-index"


@dataclass(frozen=True)
class Crate:
    name: str
    version: str
    data: bytes

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def file(self) -> str:
        return f"{self.name}-{self.version}.crate"


def crate(
    name: str,
    version: str = "1.0.0",
    *,
    answer: int = 42,
    needs: tuple[str, ...] = (),
    build: str | None = None,
    entries: Mapping[str, bytes | tarfile.TarInfo] | None = None,
) -> Crate:
    """A published crate: a library with `pub fn answer() -> u32`, its dependencies `needs`,
    an optional build script, and `entries` added or replaced by tar path below its directory."""
    lib = name.replace("-", "_")
    manifest = f'[package]\nname = "{name}"\nversion = "{version}"\nedition = "2021"\n'
    if build:
        manifest += 'build = "build.rs"\n'
    manifest += f'\n[lib]\nname = "{lib}"\npath = "src/lib.rs"\n'
    for other in needs:
        manifest += f'\n[dependencies.{other}]\nversion = "1"\n'
    source = f"pub fn answer() -> u32 {{ {answer} }}\n"
    files: dict[str, bytes | tarfile.TarInfo] = {
        "Cargo.toml": manifest.encode(),
        "src/lib.rs": source.encode(),
    }
    if build:
        files["build.rs"] = build.encode()
    files.update(entries or {})
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, value in files.items():
            if isinstance(value, bytes):
                info = tarfile.TarInfo(f"{name}-{version}/{path}")
                info.size, info.mode = len(value), 0o644
                tar.addfile(info, io.BytesIO(value))
            else:
                tar.addfile(value)
    return Crate(name, version, buffer.getvalue())


def lock(*crates: Crate, root: str = "app", needs: tuple[str, ...] = ()) -> bytes:
    """A version 4 Cargo.lock for a project named `root` that depends on `needs`, naming each
    crate with the checksum of its bytes. `needs` of each crate is read from its manifest."""
    text = f'version = 4\n\n[[package]]\nname = "{root}"\nversion = "0.1.0"\n'
    text += "dependencies = [" + ", ".join(f'"{n}"' for n in needs) + "]\n"
    for item in crates:
        wanted = _needs(item)
        text += f'\n[[package]]\nname = "{item.name}"\nversion = "{item.version}"\n'
        text += f'source = "{INDEX}"\nchecksum = "{item.digest}"\n'
        if wanted:
            text += "dependencies = [" + ", ".join(f'"{n}"' for n in wanted) + "]\n"
    return text.encode()


def _needs(item: Crate) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(item.data), mode="r:gz") as tar:
        member = tar.extractfile(f"{item.name}-{item.version}/Cargo.toml")
        assert member is not None
        found = member.read().decode().splitlines()
    return [line[len("[dependencies.") : -1] for line in found if line.startswith("[dependencies.")]


def project(
    *crates: Crate, needs: tuple[str, ...] | None = None, extra: str = ""
) -> dict[str, bytes]:
    """The files of a project `app` that depends on `needs` (every crate by default) and whose
    one test checks what `demo_dep::answer()` gives, with the lock that names `crates`."""
    wanted = needs if needs is not None else tuple(c.name for c in crates[:1])
    manifest = '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n'
    manifest += "".join(f'{n} = "1"\n' for n in wanted) + extra
    calls = ", ".join(f"{n.replace('-', '_')}::answer()" for n in wanted)
    source = f"pub fn all() -> Vec<u32> {{ vec![{calls}] }}\n"
    source += "#[test]\nfn uses_its_crates() {\n    assert!(all().iter().all(|n| *n == 42));\n}\n"
    return {
        "Cargo.toml": manifest.encode(),
        "Cargo.lock": lock(*crates, needs=wanted),
        "src/lib.rs": source.encode(),
    }


@dataclass
class Served:
    port: int
    cert: Path
    paths: list[str] = field(default_factory=list)
    tampered: set[str] = field(default_factory=set)
    status: int = 200

    def egress(self) -> Egress:
        async def resolve(host: str, port: int) -> list[str]:
            return ["127.0.0.1"]

        return Egress(
            hosts=(HOST,),
            port=self.port,
            resolve=resolve,
            permit=lambda _: True,
            extra_env={
                "RELAY_CRATES_URL": f"https://{HOST}:{self.port}/crates",
                "RELAY_CRATES_CA": "/relay/egress/ca.pem",
            },
            files={"ca.pem": self.cert},
        )


def _certificate(directory: Path) -> tuple[Path, Path]:
    cert, key = directory / "cert.pem", directory / "key.pem"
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
def registry(directory: Path, crates: tuple[Crate, ...]) -> Iterator[Served]:
    """Serve `crates` at /crates/NAME/NAME-VERSION.crate over TLS on a free port."""
    cert, key = _certificate(directory)
    state = Served(0, cert)
    held = {f"/crates/{c.name}/{c.file}": c for c in crates}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            state.paths.append(self.path)
            found = held.get(self.path)
            if state.status != 200 or found is None:
                self.send_response(state.status if state.status != 200 else 404)
                self.end_headers()
                return
            data = found.data
            if found.name in state.tampered:
                data = data[:-1] + bytes([data[-1] ^ 1])
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    state.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


@dataclass
class Box:
    root: Path
    served: Served
    deps: Dependencies
    sandboxes: Sandboxes

    def prepare(self, files: Mapping[str, bytes], directories: tuple[str, ...] = ()):  # type: ignore[no-untyped-def]
        return self.deps.prepare(self.sandboxes, MapSource(files, directories), [ENV])

    def sandbox(self, installed: Installed | None = None) -> DockerSandbox:
        found = self.sandboxes.get(ENV)
        return found if installed is None else found.with_dependencies(installed)

    def run(self, installed: Installed | None, script: str, files: Mapping[str, bytes]) -> str:
        """The log of `sh -c script` in a tree holding `files`, with `installed` mounted."""
        tree = self.root / "tree"
        tree.mkdir(exist_ok=True)
        for name, data in files.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_bytes(data)
        out = self.root / "out"
        out.mkdir(exist_ok=True)
        log = self.root / "run.log"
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


@contextmanager
def box(root: Path, crates: tuple[Crate, ...]) -> Iterator[Box]:
    with registry(root, crates) as served:
        deps = Dependencies(root / "cache", egress={"rust": served.egress()})
        yield Box(root, served, deps, Sandboxes())

"""A local HTTPS package index, wheels to put in it, and locks that name them."""

import hashlib
import http.server
import io
import json
import ssl
import subprocess
import threading
import time
import zipfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from relay_controller.deps_proxy import Egress
from relay_controller.deps_source import CommitSource

STAMP = (2020, 1, 1, 0, 0, 0)
HOSTS = ("pypi.test", "files.test")


def wheel(
    name: str,
    version: str = "1.0",
    *,
    files: Mapping[str, str] | None = None,
    tag: str = "py3-none-any",
) -> tuple[str, bytes]:
    """The file name and bytes of a wheel that holds one module, plus `files`."""
    dist = f"{name}-{version}.dist-info"
    body = {
        f"{name}/__init__.py": f"VALUE = {name!r}\n",
        f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{dist}/WHEEL": f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: {tag}\n",
        **(files or {}),
    }
    record = "".join(f"{path},,\n" for path in [*body, f"{dist}/RECORD"])
    body[f"{dist}/RECORD"] = record
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for entry, text in body.items():
            archive.writestr(zipfile.ZipInfo(entry, date_time=STAMP), text)
    return f"{name}-{version}-{tag}.whl", buffer.getvalue()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def requirement(name: str, version: str, data: bytes) -> str:
    return f"{name}=={version} --hash=sha256:{sha(data)}\n"


def lock(
    packages: Mapping[str, tuple[str, bytes]],
    *,
    requires: str = ">=3.12",
    markers: Mapping[str, str] | None = None,
) -> bytes:
    """A uv.lock for a project that depends on every package in `packages`: name to the file
    name and bytes of its wheel, or an empty file name for one with only a source distribution."""
    lines = [f'version = 1\nrequires-python = "{requires}"\n']
    deps = ", ".join(
        f'{{ name = "{name}"'
        + (f', marker = "{markers[name]}"' if markers and name in markers else "")
        + " }"
        for name in packages
    )
    lines.append(
        '[[package]]\nname = "demo"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
        f"dependencies = [{deps}]\n"
    )
    for name, (file, data) in packages.items():
        version = file.split("-")[1] if file else "1.0"
        url = f"https://files.pythonhosted.org/packages/ab/cd/{file}"
        wheels = (
            f'wheels = [{{ url = "{url}", hash = "sha256:{sha(data)}", size = {len(data)} }}]\n'
            if file
            else ""
        )
        sdist = (
            f'sdist = {{ url = "https://files.pythonhosted.org/packages/{name}-1.0.tar.gz", '
            f'hash = "sha256:{sha(data)}", size = {len(data)} }}\n'
            if not file
            else ""
        )
        lines.append(
            f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
            f'source = {{ registry = "https://pypi.org/simple" }}\n{sdist}{wheels}'
        )
    return "\n".join(lines).encode()


class MapSource:
    """A source commit that is a dictionary of files, and directories named by `directories`."""

    def __init__(self, files: Mapping[str, bytes], directories: tuple[str, ...] = ()) -> None:
        self.files, self.directories = files, directories

    def read(self, path: str) -> bytes | None:
        return self.files.get(path)

    def committed(self, path: str) -> bool:
        return path in self.files or path in self.directories

    def paths(self) -> list[str]:
        return sorted(self.files)

    def tree(self, path: str) -> str | None:
        inside = {n: d for n, d in self.files.items() if n.startswith(f"{path}/")}
        if not inside and path not in self.directories:
            return None
        return sha(json.dumps(sorted((n, sha(d)) for n, d in inside.items())).encode())


PYPROJECT = b'[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'


@dataclass
class Index:
    port: int
    cert: Path
    served: list[str]
    knobs: dict[str, float]

    def egress(self, address: str = "127.0.0.1") -> Egress:
        """An egress whose proxy sends both test names to this index, and a pip that trusts it."""
        return Egress(
            hosts=HOSTS,
            port=self.port,
            resolve=_resolver(address),
            permit=lambda _: True,
            extra_env={
                "PIP_INDEX_URL": f"https://pypi.test:{self.port}/simple",
                "PIP_CERT": "/relay/egress/ca.pem",
            },
            files={"ca.pem": self.cert},
        )


def _resolver(address: str):  # type: ignore[no-untyped-def]
    async def resolve(host: str, port: int) -> list[str]:
        return [address]

    return resolve


def _certificate(directory: Path) -> tuple[Path, Path]:
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", str(key), "-out", str(cert), "-subj", "/CN=pypi.test",
            "-addext", "subjectAltName=DNS:pypi.test,DNS:files.test",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return cert, key


@contextmanager
def index(
    directory: Path,
    wheels: Mapping[str, Mapping[str, bytes]],
    *,
    broken: bool = False,
    delay: float = 0.0,
    link_host: str = "files.test",
    drop: int = 0,
    garbage: bool = False,
) -> Iterator[Index]:
    """Serve `wheels`, project name to file name to bytes, on a free port of this machine."""
    cert, key = _certificate(directory)
    served: list[str] = []
    knobs = {"delay": delay, "drop": drop, "garbage": garbage}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            served.append(self.path)
            parts = [part for part in self.path.split("/") if part]
            if broken:
                self.send_response(503)
                self.end_headers()
                return
            if len(parts) == 2 and parts[0] == "simple":
                files = wheels.get(parts[1].replace("_", "-"))
                if files is not None:
                    links = "".join(
                        f'<a href="https://{link_host}:{server.server_port}/packages/{n}'
                        f'#sha256={sha(d)}">{n}</a>\n'
                        for n, d in files.items()
                    )
                    self._send(f"<html><body>{links}</body></html>".encode(), "text/html")
                    return
            if len(parts) == 2 and parts[0] == "packages":
                time.sleep(knobs["delay"])
                for files in wheels.values():
                    if parts[1] in files:
                        self._send(files[parts[1]], "application/octet-stream")
                        return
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
        """Takes a connection, drops the first `knobs["drop"]` of them before any TLS, and does the
        handshake of the rest in the thread that serves them, so a slow one holds up nobody."""

        def get_request(self) -> tuple[Any, Any]:
            raw, address = self.socket.accept()
            if knobs["drop"] > 0:
                knobs["drop"] -= 1
                if knobs["garbage"]:
                    raw.sendall(b"HTTP/1.1 400 not tls\r\n\r\n")
                raw.close()
                raise OSError("dropped")
            return raw, address

        def process_request_thread(self, request: Any, client_address: Any) -> None:
            try:
                request = context.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError):
                request.close()
                return
            super().process_request_thread(request, client_address)

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Index(server.server_port, cert, served, knobs)
    finally:
        server.shutdown()
        server.server_close()


GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
}
IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


def commit_source(
    tmp_path: Path,
    files: Mapping[str, bytes | str] | None = None,
    *,
    links: Mapping[str, str] | None = None,
    directories: tuple[str, ...] = (),
    gitlinks: tuple[str, ...] = (),
) -> CommitSource:
    """A real commit holding `files`, symlinks, directories with a file in them and submodule
    entries, read the way a run reads its source commit."""
    from relay_controller.workspace import Workspace

    repo = tmp_path / "source-repo"
    repo.mkdir()

    def run(*args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(repo), *args], check=True, env=GIT_ENV, capture_output=True, text=True
        )
        return done.stdout.strip()

    run("init", "-q")
    for name, data in (files or {}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data if isinstance(data, bytes) else data.encode())
    for name, target in (links or {}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).symlink_to(target)
    for name in directories:
        (repo / name).mkdir(parents=True)
        (repo / name / "inside.txt").write_text("x")
    run("add", "-A")
    for name in gitlinks:
        run("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},{name}")
    run(*IDENTITY, "commit", "-q", "--allow-empty", "-m", "x")
    head = run("rev-parse", "HEAD")
    bundle = tmp_path / "source.bundle"
    run("bundle", "create", str(bundle), "--all")
    workspace = Workspace(tmp_path / "source-work", datetime.now(UTC))
    workspace.import_bundle(bundle, head)
    return CommitSource(workspace, head)

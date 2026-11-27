"""Fixtures and probes shared by the tests that run real sandboxes."""

import os
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from relay_controller import sandbox_net
from relay_controller.dockerio import available, build_image, docker

Run = Callable[..., tuple[int | None, str]]


def sandbox_image() -> str:
    """The sandbox image, or a skip when Docker is missing unless RELAY_REQUIRE_DOCKER=1."""
    if "DOCKER_CONFIG" not in os.environ:
        os.environ["DOCKER_CONFIG"] = str(Path.home() / ".docker")
    if not available():
        message = "Docker is not available"
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return build_image()


@pytest.fixture(params=["internal", "socket"])
def net_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run the test once per sandbox network mode the host can do.

    The socket mode skips where bind-mounted sockets do not work; on a native Linux engine
    under RELAY_REQUIRE_DOCKER=1 it always runs.
    """
    mode: str = request.param
    required = os.environ.get("RELAY_REQUIRE_DOCKER") == "1"
    if mode == "socket":
        if not available():
            message = "Docker is not available"
        elif sys.platform != "linux" or sandbox_net._docker_desktop():
            message = "the socket network needs Linux with a native Docker engine"
        else:
            message = ""
        if message:
            if required and (sys.platform == "linux" or not available()):
                pytest.fail(message)
            pytest.skip(message)
    monkeypatch.setenv(sandbox_net.MODE_ENV, mode)
    return mode


def leftovers() -> list[str]:
    containers = docker("ps", "--all", "--quiet", "--filter", "label=relay.sandbox=1")
    networks = docker("network", "ls", "--quiet", "--filter", "label=relay.sandbox=1")
    sockets = Path(tempfile.gettempdir()).glob("relay-sock-*")
    return [*containers.split(), *networks.split(), *map(str, sockets)]


def snapshot(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[relative] = f"link {os.readlink(path)}"
        elif path.is_file():
            found[relative] = f"{stat.S_IMODE(path.stat().st_mode):o} {path.read_text()}"
        else:
            found[relative] = "dir"
    return found


class Serve(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = self.server.body  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


def serving(address: str, body: bytes) -> HTTPServer:
    server = HTTPServer((address, 0), Serve)
    server.body = body  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def stop(server: HTTPServer) -> None:
    server.shutdown()
    server.server_close()


def first(*filters: str, kind: str = "ps") -> str:
    """The name of the first container, or network when `kind` is "network", that matches."""
    command = (
        ("network", "ls", "--format", "{{.Name}}")
        if kind == "network"
        else ("ps", "--format", "{{.Names}}")
    )
    names = docker(*command, *filters).split()
    return names[0] if names else ""


def wait_for(find: Callable[[], str]) -> str:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if found := find():
            return found
        time.sleep(0.2)
    pytest.fail("the sandbox never started")


def running(run: Run, port: int) -> threading.Thread:
    thread = threading.Thread(
        target=lambda: run("sleep 60", gateway_port=port, timeout_seconds=90), daemon=True
    )
    thread.start()
    return thread


def connect(host: str, port: int) -> str:
    return (
        "import socket\n"
        "try:\n"
        f"    socket.create_connection(({host!r}, {port}), 4).close()\n"
        "    print('open')\n"
        "except OSError:\n"
        "    print('closed')\n"
    )

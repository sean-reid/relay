"""Fixtures and probes shared by the tests that run real sandboxes."""

import atexit
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from relay_controller import container, sandbox_labels, sandbox_net
from relay_controller.dockerio import available, build_image, docker

Run = Callable[..., tuple[int | None, str]]

SESSION_LABEL = "relay.test-session"
SESSION = uuid.uuid4().hex
OWN = ("--filter", f"label={SESSION_LABEL}={SESSION}")
SANDBOX_NAMES = "^relay-(run|hold|fwd|net)-"
SOCKET_LIMIT = 100
SHIM = Path(__file__).parent / "session_shim"
_temp: list[Path | None] = []


def session_temp() -> Path | None:
    """The temporary directory this session's sandboxes put their `relay-sock-*` directories in,
    or None when a unix socket under it would pass the path length limit."""
    if not _temp:
        directory = Path(tempfile.mkdtemp(prefix="rs-"))
        if len(str(directory)) + len("/relay-sock-xxxxxxxx/gateway.sock") < SOCKET_LIMIT:
            atexit.register(shutil.rmtree, directory, ignore_errors=True)
            _temp.append(directory)
        else:
            directory.rmdir()
            _temp.append(None)
    return _temp[0]


def session_env() -> dict[str, str]:
    """What a child process needs to label what its sandboxes create with this session."""
    path = os.pathsep.join([str(SHIM), *filter(None, [os.environ.get("PYTHONPATH")])])
    env = {"PYTHONPATH": path, "RELAY_TEST_LABEL": f"{SESSION_LABEL}={SESSION}"}
    if temp := session_temp():
        env["TMPDIR"] = str(temp)
    return env


def labelled(labels: Mapping[str, str] | None = None) -> list[str]:
    return sandbox_labels.label_options({**(labels or {}), SESSION_LABEL: SESSION})


@pytest.fixture(autouse=True)
def own_session(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a docker test, label what the sandbox creates with this session and put its socket
    directories under the session's temporary directory."""
    if request.node.get_closest_marker("docker") is not None:
        monkeypatch.setattr(container, "label_options", labelled)
        monkeypatch.setattr(sandbox_net, "label_options", labelled)
        if temp := session_temp():
            monkeypatch.setattr(tempfile, "tempdir", str(temp))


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


def socket_directories() -> set[Path]:
    """The `relay-sock-*` directories of this session, or of the machine when it has none."""
    return set((session_temp() or Path(tempfile.gettempdir())).rglob("relay-sock-*"))


def leftovers() -> list[str]:
    containers = docker("ps", "--all", "--quiet", *OWN)
    networks = docker("network", "ls", "--quiet", *OWN)
    return [*containers.split(), *networks.split(), *map(str, socket_directories())]


def named_leftovers() -> list[str]:
    """Sandbox containers and networks by name that this session owns or that carry no session
    label; another session's are not listed."""
    label = f' {{{{.Label "{SESSION_LABEL}"}}}}'
    listings = (
        docker(
            "ps", "--all", "--filter", f"name={SANDBOX_NAMES}", "--format", "{{.Names}}" + label
        ),
        docker(
            "network", "ls", "--filter", f"name={SANDBOX_NAMES}", "--format", "{{.Name}}" + label
        ),
    )
    rows = [line.partition(" ") for listing in listings for line in listing.splitlines()]
    return [name for name, _, owner in rows if owner in ("", SESSION)]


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
    names = docker(*command, *OWN, *filters).split()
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

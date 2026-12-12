"""Fixtures and probes shared by the tests that run real sandboxes."""

import atexit
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from relay_controller import container, sandbox_labels, sandbox_memory, sandbox_net
from relay_controller.dockerio import SandboxError, available, build_image, docker

Run = Callable[..., tuple[int | None, str]]

SESSION_LABEL = "relay.test-session"
SESSION = uuid.uuid4().hex
OWN_LABEL = f"{SESSION_LABEL}={SESSION}"
OWN = ("--filter", f"label={OWN_LABEL}")
SANDBOX_NAMES = "^relay-(run|hold|fwd|net)-"
SOCKET_LIMIT = 100
SOCKET_TAIL = "/relay-sock-xxxxxxxx/gateway.sock"
SHIM = Path(__file__).parent / "session_shim"
_temp: list[Path] = []
_shim_loads: list[bool] = []


def session_temp() -> Path:
    """The temporary directory this session's sandboxes put their `relay-sock-*` directories in.
    It is under the system temporary directory, or under /tmp when that is too long for a unix
    socket path; a test fails when neither fits."""
    if not _temp:
        for base in (tempfile.gettempdir(), "/tmp"):
            if len(base) + len("/rs-xxxxxxxx") + len(SOCKET_TAIL) < SOCKET_LIMIT:
                directory = Path(tempfile.mkdtemp(prefix="rs-", dir=base))
                atexit.register(shutil.rmtree, directory, ignore_errors=True)
                _temp.append(directory)
                break
        else:
            pytest.fail(
                f"no temporary directory is short enough for a gateway socket: "
                f"{tempfile.gettempdir()} and /tmp pass {SOCKET_LIMIT} characters"
            )
    return _temp[0]


def session_env() -> dict[str, str]:
    """What a child process needs to label what its sandboxes create with this session. A child
    that does not run the shim fails the test that asks for this."""
    path = os.pathsep.join([str(SHIM), *filter(None, [os.environ.get("PYTHONPATH")])])
    env = {
        "PYTHONPATH": path,
        "RELAY_TEST_LABEL": OWN_LABEL,
        "TMPDIR": str(session_temp()),
    }
    if not _shim_loads:
        code = "import sitecustomize; print(sitecustomize.__file__)"
        found = subprocess.run(
            [sys.executable, "-c", code], env={**os.environ, **env}, capture_output=True, text=True
        )
        if found.stdout.strip() != str(SHIM / "sitecustomize.py"):
            pytest.fail(f"a child does not run the session shim: {found.stdout} {found.stderr}")
        _shim_loads.append(True)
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
        monkeypatch.setattr(tempfile, "tempdir", str(session_temp()))


@pytest.fixture(autouse=True)
def pinned_machine(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Where the host has no /proc/meminfo, a test that is not a docker test reads the machine's
    memory from a file saying 64 GiB, so a stand-in for docker is never asked for it."""
    if request.node.get_closest_marker("docker") is None and not sandbox_memory.MEMINFO.exists():
        meminfo = tmp_path_factory.mktemp("machine") / "meminfo"
        meminfo.write_text(f"MemTotal: {64 * 1024 * 1024} kB\n", encoding="ascii")
        monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo)
    sandbox_memory.forget()
    yield
    sandbox_memory.forget()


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
    """The `relay-sock-*` directories of this session."""
    return set(session_temp().rglob("relay-sock-*"))


def sandbox_ids() -> tuple[set[str], set[str]]:
    """The ids of the sandbox containers and networks that this session owns or that carry no
    session label; another session's are left out."""
    label = f' {{{{.Label "{SESSION_LABEL}"}}}}'
    found = []
    for command in (("ps", "--all"), ("network", "ls")):
        listing = docker(
            *command, "--filter", "label=relay.sandbox=1", "--format", "{{.ID}}" + label
        )
        rows = [line.partition(" ") for line in listing.splitlines()]
        found.append({name for name, _, owner in rows if owner in ("", SESSION)})
    return found[0], found[1]


def leftovers() -> list[str]:
    containers, networks = sandbox_ids()
    return [*sorted(containers), *sorted(networks), *map(str, socket_directories())]


def remove_leftovers() -> None:
    """Remove what this session's own sandboxes left, so that a test that fails with them does
    not fail the tests after it as well. Only objects with this session's label go, and a docker
    that cannot be asked says nothing: the failure that matters is the test's."""
    for command, remove in (
        (("ps", "--all"), ("rm", "--force", "--volumes")),
        (("network", "ls"), ("network", "rm")),
    ):
        try:
            found = docker(*command, *OWN, "--format", "{{.ID}}").split()
            for name in found:
                docker(*remove, name, check=False)
        except SandboxError:
            continue
    for path in socket_directories():
        shutil.rmtree(path, ignore_errors=True)


def named_leftovers(pattern: str = SANDBOX_NAMES) -> list[str]:
    """Containers and networks whose names match `pattern` that this session owns or that carry no
    session label; another session's are not listed."""
    label = f' {{{{.Label "{SESSION_LABEL}"}}}}'
    listings = (
        docker("ps", "--all", "--filter", f"name={pattern}", "--format", "{{.Names}}" + label),
        docker("network", "ls", "--filter", f"name={pattern}", "--format", "{{.Name}}" + label),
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

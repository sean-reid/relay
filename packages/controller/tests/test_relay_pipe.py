import asyncio
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from relay_controller import relay_pipe

Handler = Callable[[socket.socket], None]


class Upstream:
    """A real TCP server on loopback that hands each connection to `handler` on its own thread."""

    def __init__(self, handler: Handler) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._handler = handler
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with closing(connection):
            self._handler(connection)

    def close(self) -> None:
        self._listener.close()


@pytest.fixture
def short_dir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="rp-") as directory:
        yield Path(directory)


@pytest.fixture
def serve() -> Iterator[Callable[[Handler], Upstream]]:
    made: list[Upstream] = []

    def start(handler: Handler) -> Upstream:
        made.append(Upstream(handler))
        return made[-1]

    yield start
    for upstream in made:
        upstream.close()


def read_request(connection: socket.socket) -> bytes:
    seen = b""
    while not seen.endswith(b"\r\n\r\n"):
        chunk = connection.recv(65536)
        if not chunk:
            break
        seen += chunk
    return seen


def echo_length(connection: socket.socket) -> None:
    body = read_request(connection)
    reply = b"got " + str(len(body)).encode()
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(reply), reply))


def unix_client(path: Path) -> socket.socket:
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(10)
    client.connect(str(path))
    return client


def test_a_request_and_its_response_cross_the_relay_whole(
    short_dir: Path, serve: Callable[[Handler], Upstream]
) -> None:
    upstream = serve(echo_length)
    path = short_dir / "gateway.sock"
    with relay_pipe.unix_to_tcp(path, "127.0.0.1", upstream.port):
        with closing(unix_client(path)) as client:
            client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            assert client.recv(4096).endswith(b"got 27")
        with closing(unix_client(path)) as client:
            client.sendall(b"x" * 3_000_000 + b"\r\n\r\n")
            assert client.recv(4096).endswith(b"got 3000004")


def test_a_streamed_chunk_arrives_before_the_stream_ends(
    short_dir: Path, serve: Callable[[Handler], Upstream]
) -> None:
    release = threading.Event()

    def stream(connection: socket.socket) -> None:
        read_request(connection)
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
        connection.sendall(b"data: one\n\n")
        release.wait(30)
        connection.sendall(b"data: two\n\n")

    upstream = serve(stream)
    path = short_dir / "gateway.sock"
    with (
        relay_pipe.unix_to_tcp(path, "127.0.0.1", upstream.port),
        closing(unix_client(path)) as client,
    ):
        client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        seen = b""
        while b"data: one" not in seen:
            seen += client.recv(4096)
        assert not release.is_set()
        release.set()
        while b"data: two" not in seen:
            seen += client.recv(4096)


def test_a_client_that_disconnects_mid_stream_ends_the_upstream_connection(
    short_dir: Path, serve: Callable[[Handler], Upstream]
) -> None:
    ended = threading.Event()

    def endless(connection: socket.socket) -> None:
        read_request(connection)
        connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        connection.settimeout(0.05)
        while True:
            try:
                connection.sendall(b"data: tick\n\n")
                if connection.recv(1) == b"":
                    break
            except TimeoutError:
                continue
            except OSError:
                break
        ended.set()

    upstream = serve(endless)
    path = short_dir / "gateway.sock"
    with relay_pipe.unix_to_tcp(path, "127.0.0.1", upstream.port):
        client = unix_client(path)
        client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        seen = b""
        while b"data: tick" not in seen:
            seen += client.recv(4096)
        assert not ended.is_set()
        client.close()
        assert ended.wait(10)


def test_an_upstream_that_closes_ends_the_client_connection(
    short_dir: Path, serve: Callable[[Handler], Upstream]
) -> None:
    def hang_up(connection: socket.socket) -> None:
        read_request(connection)
        connection.sendall(b"partial")

    upstream = serve(hang_up)
    path = short_dir / "gateway.sock"
    with (
        relay_pipe.unix_to_tcp(path, "127.0.0.1", upstream.port),
        closing(unix_client(path)) as client,
    ):
        client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        seen = b""
        while chunk := client.recv(4096):
            seen += chunk
        assert seen == b"partial"


def test_a_connection_with_nothing_listening_upstream_is_closed(short_dir: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        unused = probe.getsockname()[1]
    path = short_dir / "gateway.sock"
    with (
        relay_pipe.unix_to_tcp(path, "127.0.0.1", unused),
        closing(unix_client(path)) as client,
    ):
        client.sendall(b"GET / HTTP/1.1\r\n\r\n")
        assert client.recv(4096) == b""


def test_the_socket_is_gone_when_the_relay_stops(short_dir: Path) -> None:
    path = short_dir / "gateway.sock"
    with relay_pipe.unix_to_tcp(path, "127.0.0.1", 1):
        assert path.exists()
    assert not path.exists()


def test_a_socket_path_that_cannot_be_bound_raises(short_dir: Path) -> None:
    with (
        pytest.raises(FileNotFoundError),
        relay_pipe.unix_to_tcp(short_dir / "missing" / "gateway.sock", "127.0.0.1", 1),
    ):
        pass


def test_the_in_container_listener_runs_from_its_source_and_reaches_the_socket(
    short_dir: Path, serve: Callable[[Handler], Upstream]
) -> None:
    """The exact text the holder container runs, here against the host relay's socket."""
    upstream = serve(echo_length)
    path = short_dir / "gateway.sock"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    source = Path(relay_pipe.__file__).read_text(encoding="utf-8")
    with relay_pipe.unix_to_tcp(path, "127.0.0.1", upstream.port):
        holder = subprocess.Popen(
            [sys.executable, "-c", source, str(port), str(path)],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "ready"
            with socket.create_connection(("127.0.0.1", port), 10) as client:
                client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                assert client.recv(4096).endswith(b"got 27")
        finally:
            holder.kill()
            holder.wait()


def streaming_one(release: threading.Event) -> Handler:
    def stream(connection: socket.socket) -> None:
        read_request(connection)
        connection.sendall(b"HTTP/1.1 200 OK\r\n\r\ndata: a\n\n")
        release.wait(30)
        connection.sendall(b"data: b\n\n")

    return stream


def started(path: Path) -> socket.socket:
    client = unix_client(path)
    client.sendall(b"GET / HTTP/1.1\r\n\r\n")
    return client


def test_a_connection_over_the_cap_is_served_only_when_a_slot_frees_and_no_stream_is_cut(
    short_dir: Path, serve: Callable[[Handler], Upstream]
) -> None:
    release = threading.Event()
    upstream = serve(streaming_one(release))
    path = short_dir / "gateway.sock"
    with relay_pipe.unix_to_tcp(path, "127.0.0.1", upstream.port, limit=2, wait=30):
        first, second = started(path), started(path)
        assert b"data: a" in first.recv(4096)
        assert b"data: a" in second.recv(4096)
        third = started(path)
        third.settimeout(0.5)
        with pytest.raises(TimeoutError):
            third.recv(4096)
        first.close()
        third.settimeout(10)
        assert b"data: a" in third.recv(4096)
        release.set()
        assert b"data: b" in second.recv(4096)
        assert b"data: b" in third.recv(4096)
        second.close()
        third.close()


def test_a_connection_that_waits_too_long_for_a_slot_is_closed(
    short_dir: Path, serve: Callable[[Handler], Upstream]
) -> None:
    release = threading.Event()
    upstream = serve(streaming_one(release))
    path = short_dir / "gateway.sock"
    with relay_pipe.unix_to_tcp(path, "127.0.0.1", upstream.port, limit=1, wait=0.5):
        held = started(path)
        assert b"data: a" in held.recv(4096)
        with closing(started(path)) as waiting:
            assert waiting.recv(4096) == b""
        release.set()
        assert b"data: b" in held.recv(4096)
        held.close()


def test_a_listener_that_is_not_up_in_time_raises(
    monkeypatch: pytest.MonkeyPatch, short_dir: Path
) -> None:
    async def slow(*args: object, **options: object) -> None:
        await asyncio.sleep(1)
        raise OSError("late")

    monkeypatch.setattr(asyncio, "start_unix_server", slow)
    monkeypatch.setattr(relay_pipe, "START_SECONDS", 0.3)
    with (
        pytest.raises(relay_pipe.RelayStoppedError, match="did not start"),
        relay_pipe.unix_to_tcp(short_dir / "gateway.sock", "127.0.0.1", 1),
    ):
        pass


def test_a_listener_that_closes_while_serving_is_reported_by_check(
    monkeypatch: pytest.MonkeyPatch, short_dir: Path
) -> None:
    servers: list[asyncio.Server] = []
    real = asyncio.start_unix_server

    async def capture(*args: object, **options: object) -> asyncio.Server:
        servers.append(await real(*args, **options))  # type: ignore[arg-type]
        return servers[0]

    monkeypatch.setattr(asyncio, "start_unix_server", capture)
    with relay_pipe.unix_to_tcp(short_dir / "gateway.sock", "127.0.0.1", 1) as relay:
        relay.check()
        servers[0].get_loop().call_soon_threadsafe(servers[0].close)
        deadline = time.monotonic() + 10
        while not relay.stopped and time.monotonic() < deadline:
            time.sleep(0.05)
        with pytest.raises(relay_pipe.RelayStoppedError, match="the gateway relay stopped"):
            relay.check()


def test_a_holder_that_cannot_reach_the_socket_says_so_and_never_reports_ready(
    short_dir: Path,
) -> None:
    source = Path(relay_pipe.__file__).read_text(encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-c", source, "1", str(short_dir / "nothing.sock")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 1
    assert done.stdout == "the holder cannot reach the gateway socket through the mount\n"

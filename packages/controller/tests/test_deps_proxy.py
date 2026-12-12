import ipaddress
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from relay_controller.deps_proxy import Egress, Running, is_public, serve


def _resolver(*answers: str):  # type: ignore[no-untyped-def]
    async def resolve(host: str, port: int) -> list[str]:
        return list(answers)

    return resolve


@contextmanager
def echo() -> Iterator[int]:
    """A TCP server on loopback that sends back what it gets."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)

    def accept() -> None:
        while True:
            try:
                peer, _ = server.accept()
            except OSError:
                return

            def serve_one(peer: socket.socket = peer) -> None:
                with peer:
                    while data := peer.recv(65536):
                        peer.sendall(data)

            threading.Thread(target=serve_one, daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield server.getsockname()[1]
    finally:
        server.close()


@contextmanager
def tunnel(egress: Egress) -> Iterator[tuple[Running, socket.socket]]:
    with (
        serve(egress, "127.0.0.1") as running,
        socket.create_connection(("127.0.0.1", running.port), timeout=10) as peer,
    ):
        yield running, peer


def ask(running: Running, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", running.port), timeout=10) as peer:
        peer.sendall(request)
        peer.settimeout(10)
        try:
            return peer.recv(4096)
        except (TimeoutError, ConnectionError):
            return b""


def connect(host: str, port: int) -> bytes:
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.9",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "2002:7f00:1::1",
        "64:ff9b::7f00:1",
    ],
)
def test_an_address_that_is_not_public_is_refused(address: str) -> None:
    assert not is_public(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["1.1.1.1", "151.101.0.223", "2606:4700:4700::1111"])
def test_a_public_address_is_allowed(address: str) -> None:
    assert is_public(ipaddress.ip_address(address))


def test_a_tunnel_to_an_allowed_host_carries_bytes_both_ways() -> None:
    with echo() as port:
        egress = Egress(("pypi.test",), port, _resolver("127.0.0.1"), lambda _: True)
        with tunnel(egress) as (running, peer):
            peer.sendall(connect("pypi.test", port))
            assert peer.recv(4096).startswith(b"HTTP/1.1 200")
            peer.sendall(b"hello")
            assert peer.recv(4096) == b"hello"
        assert running.tally.tunnelled == ["pypi.test"]


@pytest.mark.parametrize(
    "request_line",
    [
        b"GET http://pypi.org/ HTTP/1.1\r\n\r\n",
        b"POST / HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org:80 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org:22 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org.:443 HTTP/1.1\r\n\r\n",
        b"CONNECT evil.pypi.org:443 HTTP/1.1\r\n\r\n",
        b"CONNECT other.example:443 HTTP/1.1\r\n\r\n",
        b"CONNECT 1.1.1.1:443 HTTP/1.1\r\n\r\n",
        b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n",
        b"CONNECT 169.254.169.254:443 HTTP/1.1\r\n\r\n",
        b"CONNECT [::1]:443 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org:443@evil.example:443 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org HTTP/1.1\r\n\r\n",
        b"garbage\r\n\r\n",
    ],
)
def test_a_request_for_anything_else_is_refused(request_line: bytes) -> None:
    with serve(Egress(("pypi.org",)), "127.0.0.1") as running:
        answer = ask(running, request_line)
    assert not answer.startswith(b"HTTP/1.1 200")
    assert running.tally.tunnelled == []


@pytest.mark.parametrize(
    "answers",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["10.0.0.5"],
        ["::1"],
        ["::ffff:10.0.0.5"],
        ["fd00::1"],
        ["93.184.216.34", "127.0.0.1"],
        ["2606:4700::1", "169.254.169.254"],
    ],
)
def test_a_name_that_resolves_to_a_private_address_is_refused(answers: list[str]) -> None:
    with echo() as port:
        egress = Egress(("pypi.org",), port, _resolver(*answers))
        with serve(egress, "127.0.0.1") as running:
            answer = ask(running, connect("pypi.org", port))
    assert answer.startswith(b"HTTP/1.1 502")
    assert running.tally.tunnelled == []


def test_the_proxy_connects_to_the_address_it_checked() -> None:
    with echo() as port:
        calls: list[str] = []

        def permit(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
            calls.append(str(address))
            return str(address) == "127.0.0.1"

        egress = Egress(("pypi.org",), port, _resolver("127.0.0.1"), permit)
        with serve(egress, "127.0.0.1") as running:
            assert ask(running, connect("pypi.org", port)).startswith(b"HTTP/1.1 200")
    assert calls == ["127.0.0.1"]


def drain(peer: socket.socket) -> bytes:
    """Read until the tunnel ends, by a clean close or a reset."""
    got = b""
    try:
        while chunk := peer.recv(4096):
            got += chunk
    except ConnectionResetError:
        pass
    return got


def test_a_tunnel_ends_when_the_byte_cap_is_passed() -> None:
    with echo() as port:
        egress = Egress(("pypi.org",), port, _resolver("127.0.0.1"), lambda _: True, max_bytes=100)
        with tunnel(egress) as (running, peer):
            peer.sendall(connect("pypi.org", port))
            assert peer.recv(4096).startswith(b"HTTP/1.1 200")
            peer.sendall(b"x" * 500)
            peer.settimeout(5)
            assert len(drain(peer)) < 500
        assert running.tally.stopped == ["bytes"]


def test_a_tunnel_ends_when_the_time_is_up() -> None:
    with echo() as port:
        egress = Egress(
            ("pypi.org",), port, _resolver("127.0.0.1"), lambda _: True, max_seconds=0.5
        )
        with tunnel(egress) as (running, peer):
            peer.sendall(connect("pypi.org", port))
            assert peer.recv(4096).startswith(b"HTTP/1.1 200")
            time.sleep(0.8)
            peer.sendall(b"late")
            peer.settimeout(5)
            assert drain(peer) == b""
        assert "time" in running.tally.stopped


def test_the_port_is_free_again_after_the_block() -> None:
    with serve(Egress(("pypi.org",)), "127.0.0.1") as running:
        port = running.port
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=2)

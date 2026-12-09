"""What each language's real downloader makes of a proxy that answers a CONNECT with an error:
a server error is an outage, and a refusal is not. The proxy is a local socket and the clients
are the real ones, not stand-ins for their openers."""

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from relay_controller import deps_crates, deps_go_fetch, deps_node_run

SERVER_ERRORS = ["502 Bad Gateway", "503 Service Unavailable", "504 Gateway Timeout"]


@contextmanager
def answering(status: str) -> Iterator[str]:
    """A proxy on this machine that answers every CONNECT with `status` and hangs up."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)

    def serve() -> None:
        while True:
            try:
                peer, _ = server.accept()
            except OSError:
                return
            with peer:
                peer.settimeout(5)
                try:
                    peer.recv(4096)
                    peer.sendall(f"HTTP/1.1 {status}\r\nConnection: close\r\n\r\n".encode())
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.getsockname()[1]}"
    finally:
        server.close()


@pytest.fixture(autouse=True)
def through(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NO_PROXY", "no_proxy", "RELAY_CRATES_URL", "RELAY_CRATES_CA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("time.sleep", lambda seconds: None)


def point(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, url)


NPM = {
    "name": "left-pad",
    "version": "1.0.0",
    "url": "https://registry.npmjs.org/left-pad/-/left-pad-1.0.0.tgz",
    "integrity": "sha512-" + "A" * 86 + "==",
}


@pytest.mark.parametrize("status", SERVER_ERRORS)
def test_node_reads_a_proxy_that_cannot_reach_the_registry_as_an_outage(
    status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with answering(status) as url:
        point(monkeypatch, url)
        with pytest.raises(OSError, match="Tunnel connection failed") as caught:
            deps_node_run.download(NPM, tmp_path / "x.tgz")
    assert not isinstance(caught.value, deps_node_run.RefusalError)


def test_node_reads_a_proxy_that_refuses_the_host_as_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with answering("403 Forbidden") as url:
        point(monkeypatch, url)
        with pytest.raises(deps_node_run.RefusalError, match="refused by the proxy"):
            deps_node_run.download(NPM, tmp_path / "x.tgz")


@pytest.mark.parametrize("status", SERVER_ERRORS)
def test_go_reads_a_proxy_that_cannot_reach_the_registry_as_an_outage(
    status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = deps_go_fetch.Client(deps_go_fetch.PROXY)
    with answering(status) as url:
        point(monkeypatch, url)
        with pytest.raises(deps_go_fetch.UnreachableError, match="Tunnel connection failed"):
            client.download("/x/@v/v1.0.0.mod", tmp_path / "f", 1 << 20, "x v1.0.0")


def test_go_reads_a_proxy_that_refuses_the_host_as_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = deps_go_fetch.Client(deps_go_fetch.PROXY)
    with answering("403 Forbidden") as url:
        point(monkeypatch, url)
        with pytest.raises(deps_go_fetch.RefusedError, match="the proxy refused"):
            client.download("/x/@v/v1.0.0.mod", tmp_path / "f", 1 << 20, "x v1.0.0")


@pytest.mark.parametrize("status", SERVER_ERRORS)
def test_rust_reads_a_proxy_that_cannot_reach_the_registry_as_an_outage(
    status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with answering(status) as url:
        point(monkeypatch, url)
        with pytest.raises(deps_crates.OutageError, match="Tunnel connection failed"):
            deps_crates._download("serde", "1.0.0", "a" * 64, str(tmp_path))


def test_rust_reads_a_proxy_that_refuses_the_host_as_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with answering("403 Forbidden") as url:
        point(monkeypatch, url)
        with pytest.raises(deps_crates.CrateError, match="a host the proxy refused"):
            deps_crates._download("serde", "1.0.0", "a" * 64, str(tmp_path))

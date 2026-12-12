import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import harness


def test_a_free_port_can_be_bound() -> None:
    port = harness.free_port()
    with socket.socket() as probe:
        probe.bind((harness.LOOPBACK, port))


def test_the_environment_wins_over_a_free_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("E2E_API_PORT", "51234")
    assert harness.port_from("E2E_API_PORT") == 51234
    monkeypatch.delenv("E2E_API_PORT")
    assert harness.port_from("E2E_API_PORT") != 51234


def test_a_garbled_reply_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    listener = socket.socket()
    listener.bind((harness.LOOPBACK, 0))
    listener.listen()

    def answer() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(4096)
            connection.sendall(b"not http\r\n\r\n")

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    monkeypatch.setattr(
        harness, "API_URL", f"http://{harness.LOOPBACK}:{listener.getsockname()[1]}"
    )
    stack = object.__new__(harness.Stack)
    stack.idp = SimpleNamespace(issuer="http://issuer", clock=SimpleNamespace(seconds=1.0))
    try:
        assert stack._answers_as_this_stack() is False
    finally:
        thread.join(5)
        listener.close()

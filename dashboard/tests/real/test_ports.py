import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import harness


def test_free_ports_are_distinct_and_can_be_bound() -> None:
    ports = harness.free_ports(4)
    assert len(set(ports)) == 4
    for port in ports:
        with socket.socket() as probe:
            probe.bind((harness.LOOPBACK, port))


def test_the_environment_wins_and_an_empty_value_is_unset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("E2E_API_PORT", "51234")
    monkeypatch.setenv("E2E_IDP_PORT", "")
    monkeypatch.delenv("E2E_CONTROL_PORT", raising=False)
    api, idp, control = harness.ports_from("E2E_API_PORT", "E2E_IDP_PORT", "E2E_CONTROL_PORT")
    assert api == 51234
    assert len({idp, control}) == 2
    printed = capsys.readouterr().out
    assert f"E2E_IDP_PORT={idp}" in printed
    assert f"E2E_CONTROL_PORT={control}" in printed
    assert "E2E_API_PORT" not in printed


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

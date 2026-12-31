"""A stand-in server that does not start says whether it died or was slow, and what it wrote."""

import os
import sys
from pathlib import Path

import pytest
import stand_in_start


def _failure(tmp_path: Path, script: str, seconds: float) -> str:
    with pytest.raises(RuntimeError) as raised:
        stand_in_start.start(
            [sys.executable, "-c", script], tmp_path / "server.log", os.environ, seconds
        )
    return str(raised.value)


def test_a_server_that_exits_is_reported_with_its_code_and_output(tmp_path: Path) -> None:
    message = _failure(tmp_path, "print('no room'); raise SystemExit(3)", 30)

    assert "exited with code 3" in message
    assert "no room" in message


def test_a_server_that_hangs_is_reported_as_still_running(tmp_path: Path) -> None:
    message = _failure(tmp_path, "import time; print('importing'); time.sleep(600)", 10)

    assert "was still running after 10." in message
    assert "had not bound a port" in message
    assert "importing" in message


def test_a_server_that_listens_and_never_answers_is_reported_with_its_port(tmp_path: Path) -> None:
    script = """
import os, socket, time
held = socket.create_server(("127.0.0.1", 0))
with open(os.environ["STAND_IN_PORT_FILE"] + ".part", "w") as written:
    written.write(str(held.getsockname()[1]))
os.replace(written.name, os.environ["STAND_IN_PORT_FILE"])
time.sleep(600)
"""
    message = _failure(tmp_path, script, 10)

    assert "did not answer on port" in message
    assert "It wrote no output." in message

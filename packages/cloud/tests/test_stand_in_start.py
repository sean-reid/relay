"""A stand-in server that does not start says whether it died or was slow, and what it wrote."""

import os
import subprocess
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


def test_moto_is_given_the_port_the_server_bound(tmp_path: Path) -> None:
    script = """
import os, sys
from werkzeug.serving import make_server
import stand_in_server

os.environ["MOTO_PORT"] = "0"
stand_in_server._report_the_port(sys.argv[1])
server = make_server("127.0.0.1", 0, lambda environ, respond: [])
server.log_startup()
server.server_close()
print(server.port, os.environ["MOTO_PORT"], open(sys.argv[1]).read())
"""
    support = Path(stand_in_start.__file__).parent
    ran = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "port")],
        env={**os.environ, "PYTHONPATH": str(support)},
        capture_output=True,
        text=True,
        check=True,
    )

    bound, moto, written = ran.stdout.split()
    assert bound != "0"
    assert moto == written == bound

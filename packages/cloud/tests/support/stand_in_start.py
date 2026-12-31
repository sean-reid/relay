"""Starts the stand-in server, and says why when it does not start."""

import http.client
import subprocess
import time
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path

START_SECONDS = 60.0
TAIL_CHARACTERS = 4000


def start(
    command: Sequence[str], log: Path, env: Mapping[str, str], seconds: float = START_SECONDS
) -> "tuple[subprocess.Popen[bytes], int]":
    """Returns the server and its port once it answers.

    The server binds a port of its own choosing and writes it to STAND_IN_PORT_FILE, so no other
    process can take the port between the choice and the bind."""
    port_file = log.with_name(f"{log.name}.port")
    port_file.unlink(missing_ok=True)
    with log.open("w") as output:
        process = subprocess.Popen(
            command,
            stdout=output,
            stderr=subprocess.STDOUT,
            env={**env, "STAND_IN_PORT_FILE": str(port_file), "PYTHONUNBUFFERED": "1"},
        )
    began = time.monotonic()
    port: int | None = None
    refusal: Exception | None = None
    while True:
        if port is None and port_file.exists():
            port = int(port_file.read_text())
        if port is not None:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/moto-api/", timeout=2).read()
                return process, port
            except (OSError, http.client.HTTPException) as error:
                refusal = error
        code = process.poll()
        waited = time.monotonic() - began
        if code is not None:
            what = f"exited with code {code} after {waited:.1f} s"
            break
        if waited >= seconds:
            state = (
                "had not bound a port"
                if port is None
                else f"did not answer on port {port}: {refusal!r}"
            )
            what = f"was still running after {waited:.1f} s but {state}"
            process.kill()
            process.wait()
            break
        time.sleep(0.05)
    tail = log.read_text(errors="replace")[-TAIL_CHARACTERS:].strip()
    said = f"The end of its output:\n{tail}" if tail else "It wrote no output."
    raise RuntimeError(f"the stand-in server did not start: it {what}. {said}")

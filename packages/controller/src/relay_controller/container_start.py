"""Start a created container, bound its log and its time, and report how it ended."""

import contextlib
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from relay_controller.dockerio import SandboxError, docker

STARTED = ("running", "exited", "dead")


@dataclass(frozen=True)
class Finished:
    """How a container ended: `status` is None when the timeout killed it."""

    status: int | None
    oom_killed: bool = False


def _drain(pipe: BinaryIO, sink: BinaryIO, limit: int, cut: threading.Event) -> None:
    """Copy the head of the stream to `sink` and keep reading so the writer never blocks."""
    written = 0
    while data := pipe.read1(65536):  # type: ignore[attr-defined]
        room = max(limit - written, 0)
        sink.write(data[:room])
        written += min(room, len(data))
        if len(data) > room:
            cut.set()


def _finished(name: str) -> Finished:
    fields = docker(
        "inspect",
        "--format",
        "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}} {{.State.Error}}",
        name,
    ).split(maxsplit=3)
    if len(fields) < 3 or fields[0] not in STARTED:
        detail = fields[3].strip() if len(fields) > 3 else " ".join(fields)
        raise SandboxError(f"the container did not start: {detail}")
    try:
        return Finished(int(fields[1]), fields[2] == "true")
    except ValueError as error:
        raise SandboxError(f"docker reported an exit status of {fields[1]!r}") from error


def start(name: str, timeout_seconds: float, log: Path, max_log_bytes: int) -> Finished:
    with log.open("wb") as sink:
        try:
            client = subprocess.Popen(
                ["docker", "start", "--attach", name],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except OSError as error:
            raise SandboxError(f"docker start failed: {error}") from error
        assert client.stdout is not None
        cut = threading.Event()
        reader = threading.Thread(
            target=_drain, args=(client.stdout, sink, max_log_bytes, cut), daemon=True
        )
        reader.start()
        timed_out = False
        try:
            try:
                client.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                docker("kill", name, check=False)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    client.wait(timeout=60)
        finally:
            if client.poll() is None:
                docker("kill", name, check=False)
                client.kill()
                client.wait()
            reader.join(30)
            if cut.is_set():
                sink.write(f"\n[relay: log cut after {max_log_bytes} bytes]\n".encode())
    return Finished(None) if timed_out else _finished(name)

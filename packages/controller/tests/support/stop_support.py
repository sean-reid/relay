"""Say where a process that was asked to stop is waiting, when it does not stop in time.

A process started with `stacks_env` writes the stacks of all its threads to a file when it gets
SIGUSR1; the session shim of the tests registers that."""

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from sandbox_fixtures import OWN

from relay_controller.dockerio import SandboxError, docker

STACKS = "RELAY_TEST_STACKS"
_logs: dict[int, Path | None] = {}


def stacks_path(log: Path) -> Path:
    return log.with_name(f"{log.name}.stacks")


def stacks_env(log: Path) -> dict[str, str]:
    """The environment that has a child write its thread stacks beside `log` on SIGUSR1."""
    return {STACKS: str(stacks_path(log))}


def remember(process: subprocess.Popen[bytes], log: Path) -> None:
    _logs[process.pid] = log


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-6000:] or "(empty)"
    except OSError:
        return "(none)"


def wait_for_exit(
    process: subprocess.Popen[bytes], seconds: float, *, log: Path | None = None
) -> int:
    """The exit status of `process`, or a failure that prints its log, its thread stacks and the
    session's containers when it is still running after `seconds`."""
    where = log or _logs.get(process.pid)
    try:
        code = process.wait(seconds)
    except subprocess.TimeoutExpired:
        pass
    else:
        if code < 0 and where is not None:
            print(where.read_text(encoding="utf-8", errors="replace"))
        return code
    stacks = "(no log to put them beside)"
    if where is not None:
        with_stacks = stacks_path(where)
        os.kill(process.pid, signal.SIGUSR1)
        time.sleep(1)
        stacks = _read(with_stacks)
    try:
        listing = docker("ps", "--all", "--no-trunc", "--format", "{{.Names}} {{.Status}}", *OWN)
    except SandboxError as error:
        listing = f"(docker did not answer: {error})"
    pytest.fail(
        f"the process did not end {seconds:g} seconds after it was asked to\n"
        f"its log:\n{_read(where) if where else '(none)'}\n"
        f"its stacks:\n{stacks}\n"
        f"docker ps --all:\n{listing}"
    )

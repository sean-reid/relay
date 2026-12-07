"""Through the real worker loop: a Docker daemon that stops answering, or a network that does not,
is an outage the task waits out, and a Docker error from a healthy daemon stays bounded."""

import errno
import json
import socket
import stat
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Machine
from loop_harness import machine as machine
from loop_harness import submit as submit
from scripted import ScriptedSandbox

from relay_controller import dockerio
from relay_controller.crashes import CRASHED, CUT_OFF
from relay_controller.dockerio import available, docker
from relay_controller.enduring import NOTICE_REASON, REPEATED_REASON
from relay_controller.notices import NOTICES
from relay_domain.states import TaskState
from relay_worker import loop_main
from relay_worker.loop_holds import DOCKER_REASON

STOPPED = "Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?"
SCRIPT = f"""#!/bin/sh
here=$(dirname "$0")
case "$1" in
info)
  if [ -e "$here/hung" ]; then sleep 5; fi
  if [ -e "$here/down" ]; then echo '{STOPPED}' >&2; exit 1; fi
  if [ -e "$here/blip" ]; then rm "$here/blip"; echo '{STOPPED}' >&2; exit 1; fi
  echo 27.0.1 ;;
run)
  if [ -e "$here/slow" ]; then sleep 5; fi
  if [ -e "$here/refuse" ]; then echo 'docker: invalid reference format' >&2; exit 125; fi
  if [ -e "$here/down" ]; then echo '{STOPPED}' >&2; exit 125; fi
  left=$(cat "$here/blips" 2>/dev/null || echo 0)
  if [ "$left" -gt 0 ]; then
    echo $((left - 1)) > "$here/blips"
    touch "$here/blip"
    echo '{STOPPED}' >&2
    exit 125
  fi ;;
esac
"""


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `docker` on the path that answers as a daemon that restarts, stops or stays well would."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "docker"
    script.write_text(SCRIPT)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setattr(loop_main, "available", available)
    return bin_dir


def _runs_docker(
    machine: Machine, before: Callable[[], None] = lambda: None, timeout: float = 120
) -> ScriptedSandbox:
    """A sandbox whose attempt starts a container through the real docker command line, and that
    otherwise does what the machine's own does."""

    def behave(tree: Path, out: Path) -> int | None:
        before()
        docker("run", "--rm", "image", timeout=timeout)
        return machine._behave(tree, out)

    return ScriptedSandbox(behave)


def _notices(machine: Machine) -> list[dict[str, Any]]:
    path = machine.store.scratch.root / NOTICES
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _task(machine: Machine, run_id: str) -> Any:
    (found,) = [t for t in machine.store.tasks(run_id) if t.task_id == "api"]
    return found


def _cycle(machine: Machine) -> None:
    machine.clock.jump(timedelta(hours=2))
    machine.run()


def test_a_daemon_that_restarts_between_attempts_never_fails_the_task(
    machine: Machine, submit: Callable[..., str], daemon: Path
) -> None:
    (daemon / "blips").write_text("5")
    run_id = submit("one")
    machine.sandbox = _runs_docker(machine)
    for _ in range(5):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    attempts = machine.store.attempts(run_id, "api")
    assert len(attempts) == 5
    assert all(a.detail.startswith(f"{CUT_OFF}docker run failed") for a in attempts)
    assert {n["reason"] for n in _notices(machine)} == {NOTICE_REASON}
    _cycle(machine)
    assert len(machine.store.attempts(run_id, "api")) == 6


def test_a_daemon_that_stays_down_holds_the_run_and_tells_the_owner(
    machine: Machine, submit: Callable[..., str], daemon: Path
) -> None:
    run_id = submit("one")
    machine.sandbox = _runs_docker(machine, lambda: (daemon / "down").touch())
    _cycle(machine)
    assert len(machine.sandbox.calls) == 1
    for _ in range(4):
        _cycle(machine)
    assert len(machine.sandbox.calls) == 1
    task = _task(machine, run_id)
    assert (task.state, task.attempts) == (TaskState.READY, 1)
    (attempt,) = machine.store.attempts(run_id, "api")
    assert attempt.detail.startswith(CUT_OFF)
    assert {n["reason"] for n in _notices(machine)} == {DOCKER_REASON}
    (daemon / "down").unlink()
    machine.sandbox = ScriptedSandbox(machine._behave)
    _cycle(machine)
    assert len(machine.sandbox.calls) == 1


def test_a_docker_command_that_times_out_while_the_daemon_answers_is_a_counted_crash(
    machine: Machine, submit: Callable[..., str], daemon: Path
) -> None:
    (daemon / "slow").touch()
    run_id = submit("one")
    machine.sandbox = _runs_docker(machine, timeout=1)
    _cycle(machine)
    (attempt,) = machine.store.attempts(run_id, "api")
    assert attempt.detail.startswith(f"{CRASHED}docker run failed")
    assert "timed out" in attempt.detail


def test_a_daemon_too_slow_to_probe_leaves_the_crash_counted_and_holds_the_next_carry(
    machine: Machine, submit: Callable[..., str], daemon: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dockerio, "PROBE_SECONDS", 1)
    monkeypatch.setattr(dockerio, "AVAILABLE_SECONDS", 1)
    (daemon / "refuse").touch()
    run_id = submit("one")
    machine.sandbox = _runs_docker(machine, lambda: (daemon / "hung").touch())
    _cycle(machine)
    (attempt,) = machine.store.attempts(run_id, "api")
    assert attempt.detail.startswith(CRASHED)
    for _ in range(3):
        _cycle(machine)
    assert len(machine.sandbox.calls) == 1
    assert {n["reason"] for n in _notices(machine)} == {DOCKER_REASON}
    assert _task(machine, run_id).state is TaskState.READY


def test_a_docker_error_from_a_daemon_that_answers_fails_the_task_as_before(
    machine: Machine, submit: Callable[..., str], daemon: Path
) -> None:
    (daemon / "refuse").touch()
    run_id = submit("one")
    machine.sandbox = _runs_docker(machine)
    for _ in range(2):
        _cycle(machine)
    assert _task(machine, run_id).state is TaskState.FAILED
    attempts = machine.store.attempts(run_id, "api")
    assert len(attempts) == 2
    assert all(a.detail.startswith(f"{CRASHED}docker run failed") for a in attempts)
    assert [n["reason"] for n in _notices(machine)] == [REPEATED_REASON]


@pytest.mark.parametrize(
    "error",
    [
        socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
    ],
)
def test_a_network_that_is_away_never_fails_the_task(
    machine: Machine, submit: Callable[..., str], error: OSError
) -> None:
    def behave(tree: Path, out: Path) -> int | None:
        raise error

    run_id = submit("one")
    machine.sandbox = ScriptedSandbox(behave)
    for _ in range(5):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    attempts = machine.store.attempts(run_id, "api")
    assert len(attempts) == 5
    assert all(a.detail.startswith(CUT_OFF) for a in attempts)

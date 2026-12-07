"""Which worker exceptions are outages: the Docker daemon being away, and the network."""

import errno
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from relay_controller import dockerio
from relay_controller.container import SetupError
from relay_controller.crashes import CRASHED, CUT_OFF, REFUSED, crash_detail, is_outage
from relay_controller.dockerio import Daemon
from relay_controller.scripted import ProviderRefusedError

STOPPED = "Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?"


def daemon(monkeypatch: pytest.MonkeyPatch, *, info: list[str]) -> list[list[str]]:
    """Docker commands that fail with a generic error; `info` answers as `info` says, one value
    for each time it is asked and the last for every time after: `up`, `down`, `slow`, or
    `broken` for a failure that is not a lost connection."""
    asked: list[list[str]] = []

    def run(args: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        asked.append(args)
        if args[1] != "info":
            return subprocess.CompletedProcess(args, 125, "", "docker: no such image")
        kind = info.pop(0) if len(info) > 1 else info[0]
        if kind == "slow":
            raise subprocess.TimeoutExpired(args, 10)
        if kind == "up":
            return subprocess.CompletedProcess(args, 0, "27\n", "")
        text = STOPPED if kind == "down" else "permission denied while trying to connect"
        return subprocess.CompletedProcess(args, 1, "", text)

    monkeypatch.setattr("relay_controller.dockerio.subprocess.run", run)
    return asked


def failure(command: str = "run") -> dockerio.SandboxError:
    with pytest.raises(dockerio.SandboxError) as raised:
        dockerio.docker(command, "image")
    return raised.value


def test_an_error_while_the_daemon_answers_is_the_requests_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = daemon(monkeypatch, info=["up"])
    error = failure()
    assert error.daemon is Daemon.UP
    assert not is_outage(error)
    assert crash_detail(error).startswith(CRASHED)
    assert len(asked) == 2


@pytest.mark.parametrize("kind", ["slow", "broken"])
def test_a_daemon_too_slow_or_failing_otherwise_is_not_down(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    daemon(monkeypatch, info=[kind])
    error = failure()
    assert error.daemon is Daemon.UP
    assert not is_outage(error)


def test_an_error_while_the_daemon_was_down_is_an_outage_though_it_answers_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon(monkeypatch, info=["down", "up"])
    error = failure()
    assert error.daemon is Daemon.DOWN
    assert is_outage(error)
    assert crash_detail(error).startswith(CUT_OFF)


def test_an_unprobed_error_is_probed_once_when_it_is_classified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = daemon(monkeypatch, info=["down"])
    assert is_outage(dockerio.SandboxError("docker start failed: broken pipe"))
    assert len(asked) == 1
    daemon(monkeypatch, info=["up"])
    assert not is_outage(dockerio.SandboxError("docker start failed: broken pipe"))
    daemon(monkeypatch, info=["slow"])
    assert not is_outage(dockerio.SandboxError("docker start failed: broken pipe"))


def test_a_setup_error_is_never_an_outage_and_is_not_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = daemon(monkeypatch, info=["down"])
    assert not is_outage(SetupError("setup exited with status 1"))
    assert asked == []


def test_a_failing_info_is_not_probed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = daemon(monkeypatch, info=["down"])
    assert not dockerio.available()
    assert len(asked) == 1


def test_a_missing_docker_binary_is_an_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("docker")

    monkeypatch.setattr("relay_controller.dockerio.subprocess.run", run)
    assert is_outage(failure())


@pytest.mark.parametrize(
    "error",
    [
        socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
        socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        OSError(errno.ENETDOWN, "Network is down"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        OSError(errno.EHOSTDOWN, "Host is down"),
    ],
)
def test_a_name_that_does_not_resolve_and_an_unreachable_network_are_outages(
    error: OSError,
) -> None:
    assert is_outage(error)


@pytest.mark.parametrize("code", [errno.ENOENT, errno.EACCES, errno.EEXIST])
def test_other_oserrors_stay_the_requests_own(code: int) -> None:
    assert not is_outage(OSError(code, "no"))


def test_a_refused_key_has_its_own_prefix() -> None:
    assert crash_detail(ProviderRefusedError("no")) == f"{REFUSED}no"


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker client")
@pytest.mark.parametrize("listening", ["missing", "bound"])
def test_the_real_client_reports_an_unreachable_daemon_in_the_words_the_probe_matches(
    monkeypatch: pytest.MonkeyPatch, listening: str
) -> None:
    path = Path(tempfile.mkdtemp(dir="/tmp")) / "d.sock"
    nobody = socket.socket(socket.AF_UNIX)
    if listening == "bound":
        nobody.bind(str(path))
    monkeypatch.setenv("DOCKER_HOST", f"unix://{path}")
    try:
        assert dockerio.probe_daemon() is Daemon.DOWN
        assert not dockerio.available()
        error = failure("rm")
        assert error.daemon is Daemon.DOWN
        assert is_outage(error)
    finally:
        nobody.close()
        shutil.rmtree(path.parent)

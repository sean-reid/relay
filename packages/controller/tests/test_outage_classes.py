"""Which worker exceptions are outages: the Docker daemon being away, and the network."""

import errno
import socket
import subprocess
from typing import Any

import pytest

from relay_controller import dockerio
from relay_controller.crashes import CRASHED, CUT_OFF, REFUSED, crash_detail, is_outage
from relay_controller.scripted import ProviderRefusedError

STOPPED = "Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?"


def daemon(monkeypatch: pytest.MonkeyPatch, *, answers: list[bool]) -> list[list[str]]:
    """Docker commands that fail with the daemon's message; `info` answers as `answers` says, one
    value for each time it is asked, the last one for every time after."""
    asked: list[list[str]] = []

    def run(args: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        asked.append(args)
        if args[1] == "info":
            up = answers.pop(0) if len(answers) > 1 else answers[0]
            return subprocess.CompletedProcess(args, 0 if up else 1, "27\n", "" if up else STOPPED)
        return subprocess.CompletedProcess(args, 125, "", STOPPED)

    monkeypatch.setattr("relay_controller.dockerio.subprocess.run", run)
    return asked


def failure(command: str = "run") -> dockerio.SandboxError:
    with pytest.raises(dockerio.SandboxError) as raised:
        dockerio.docker(command, "image")
    return raised.value


def test_an_error_while_the_daemon_answers_is_the_requests_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon(monkeypatch, answers=[True])
    error = failure()
    assert not error.daemon_away
    assert not is_outage(error)
    assert crash_detail(error).startswith(CRASHED)


def test_an_error_while_the_daemon_did_not_answer_is_an_outage_though_it_answers_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon(monkeypatch, answers=[False, True])
    error = failure()
    assert error.daemon_away
    assert is_outage(error)
    assert crash_detail(error).startswith(CUT_OFF)


def test_an_error_raised_where_nothing_was_probed_is_an_outage_when_the_daemon_is_away_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon(monkeypatch, answers=[False])
    assert is_outage(dockerio.SandboxError("docker start failed: broken pipe"))
    daemon(monkeypatch, answers=[True])
    assert not is_outage(dockerio.SandboxError("docker start failed: broken pipe"))


def test_a_failing_info_is_not_probed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = daemon(monkeypatch, answers=[False])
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

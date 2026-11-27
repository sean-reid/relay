import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from relay_controller import relay_pipe, sandbox_net
from relay_controller.dockerio import SandboxError


class HostSys:
    """The real `sys` with the platform replaced."""

    def __init__(self, platform: str) -> None:
        self.platform = platform

    def __getattr__(self, name: str) -> object:
        return getattr(sys, name)


def host(monkeypatch: pytest.MonkeyPatch, platform: str, desktop: bool, wanted: str = "") -> None:
    monkeypatch.setattr(sandbox_net, "sys", HostSys(platform))
    monkeypatch.setattr(sandbox_net, "_docker_desktop", lambda: desktop)
    monkeypatch.setenv(sandbox_net.MODE_ENV, wanted)


@pytest.mark.parametrize(
    ("platform", "desktop", "expected"),
    [
        ("linux", False, "socket"),
        ("linux", True, "internal"),
        ("darwin", True, "internal"),
        ("darwin", False, "internal"),
    ],
)
def test_the_default_mode_follows_the_host(
    monkeypatch: pytest.MonkeyPatch, platform: str, desktop: bool, expected: str
) -> None:
    host(monkeypatch, platform, desktop)
    assert sandbox_net.mode() == expected


def test_the_internal_network_can_be_chosen_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    host(monkeypatch, "linux", False, "internal")
    assert sandbox_net.mode() == "internal"


@pytest.mark.parametrize(("platform", "desktop"), [("darwin", True), ("linux", True)])
def test_the_socket_mode_is_refused_where_bind_mounted_sockets_do_not_work(
    monkeypatch: pytest.MonkeyPatch, platform: str, desktop: bool
) -> None:
    host(monkeypatch, platform, desktop, "socket")
    with pytest.raises(SandboxError, match="RELAY_SANDBOX_NET=socket needs Linux"):
        sandbox_net.mode()


def test_an_unknown_mode_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    host(monkeypatch, "linux", False, "tcp")
    with pytest.raises(SandboxError, match="not one of socket, internal"):
        sandbox_net.mode()


def test_the_gateway_listens_on_loopback_in_socket_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    host(monkeypatch, "linux", False, "socket")
    assert sandbox_net.bind_address() == "127.0.0.1"


def test_the_socket_directory_is_private_and_removed_when_docker_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []

    def refuse(*args: str, **options: object) -> str:
        directory = next(Path(tempfile.gettempdir()).glob("relay-sock-*"))
        seen.append(directory.stat().st_mode & 0o777)
        raise SandboxError("docker create failed: no")

    with tempfile.TemporaryDirectory(prefix="rp-") as short:
        monkeypatch.setattr(tempfile, "tempdir", short)
        monkeypatch.setattr(sandbox_net, "docker", refuse)
        with (
            pytest.raises(SandboxError, match="docker create failed"),
            sandbox_net._socket_gateway("image", 1),
        ):
            pass
        assert set(seen) == {0o700}
        assert list(Path(short).iterdir()) == []


def test_the_internal_override_on_a_native_linux_engine_warns_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sandbox_net, "_warned", False)
    host(monkeypatch, "linux", False, "internal")
    sandbox_net.mode()
    sandbox_net.mode()
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("warning: RELAY_SANDBOX_NET=internal on a native Linux engine")


@pytest.mark.parametrize(
    ("platform", "desktop", "wanted"), [("darwin", True, "internal"), ("linux", False, "")]
)
def test_no_warning_where_the_internal_network_is_the_default_or_the_choice_is_not_the_override(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
    desktop: bool,
    wanted: str,
) -> None:
    monkeypatch.setattr(sandbox_net, "_warned", False)
    host(monkeypatch, platform, desktop, wanted)
    sandbox_net.mode()
    assert capsys.readouterr().err == ""


def test_a_relay_that_stops_during_the_attempt_ends_it_with_a_sandbox_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[relay_pipe.Relay] = []
    real = relay_pipe.unix_to_tcp

    @contextmanager
    def recording(*args: object, **options: object) -> Iterator[relay_pipe.Relay]:
        with real(*args, **options) as relay:  # type: ignore[arg-type]
            seen.append(relay)
            yield relay

    def engine(*args: str, **options: object) -> str:
        return {"logs": "ready\n", "inspect": "true\n"}.get(args[0], "")

    monkeypatch.setattr(relay_pipe, "unix_to_tcp", recording)
    monkeypatch.setattr(sandbox_net, "docker", engine)
    with tempfile.TemporaryDirectory(prefix="rp-") as short:
        monkeypatch.setattr(tempfile, "tempdir", short)
        with (
            pytest.raises(SandboxError, match="the gateway relay stopped"),
            sandbox_net._socket_gateway("image", 1),
        ):
            seen[0].stopped.append("the listener closed")
        assert list(Path(short).iterdir()) == []

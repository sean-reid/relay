import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from relay_controller import sandbox_net
from relay_controller.dockerio import SandboxError


def host(monkeypatch: pytest.MonkeyPatch, platform: str, desktop: bool, wanted: str = "") -> None:
    monkeypatch.setattr(sandbox_net, "sys", SimpleNamespace(platform=platform))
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

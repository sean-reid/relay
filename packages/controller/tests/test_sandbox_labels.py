"""The labels on what the sandbox creates, as the arguments docker is given."""

import tempfile
from pathlib import Path

import pytest

from relay_controller import container, sandbox_net
from relay_controller.container import DockerSandbox
from relay_controller.dockerio import SandboxError
from relay_controller.environments import Sandboxes
from relay_controller.sandbox_labels import (
    INSTANCE,
    STORE,
    label_options,
    sandbox_labels,
    store_label,
)

LABELS = {STORE: "0123456789abcdef", INSTANCE: "f" * 32}
ALL = ["relay.store=0123456789abcdef", f"relay.instance={'f' * 32}", "relay.sandbox=1"]


def labelled(args: list[str]) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == "--label"]


def test_no_labels_leave_the_sandbox_label_alone() -> None:
    assert label_options(None) == ["--label", "relay.sandbox=1"]


def test_the_extra_labels_come_first_and_cannot_replace_the_sandbox_label() -> None:
    options = label_options({**LABELS, "relay.sandbox": "0"})
    assert [options[i + 1] for i in range(0, len(options), 2)] == ALL


def test_the_store_label_is_sixteen_hex_digits_that_follow_the_root_and_the_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = store_label(tmp_path / "one")
    assert len(first) == 16
    int(first, 16)
    assert store_label(tmp_path / "one") == first
    assert store_label(tmp_path / "two") != first
    (tmp_path / "link").symlink_to(tmp_path / "one")
    assert store_label(tmp_path / "link") == first
    monkeypatch.setattr("socket.gethostname", lambda: "another-machine")
    assert store_label(tmp_path / "one") != first


def test_the_instance_label_is_one_value_for_the_process(tmp_path: Path) -> None:
    first, second = sandbox_labels(tmp_path / "one"), sandbox_labels(tmp_path / "two")
    assert first[INSTANCE] == second[INSTANCE]
    assert len(first[INSTANCE]) == 32
    assert first[STORE] != second[STORE]


def create_args(monkeypatch: pytest.MonkeyPatch, sandbox: DockerSandbox) -> list[str]:
    seen: list[list[str]] = []

    def docker(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        seen.append(list(args))
        return ""

    monkeypatch.setattr(container, "docker", docker)
    sandbox._create("relay-run-x", ["true"], [], {}, "none", [])
    (found,) = [args for args in seen if args[0] == "create"]
    return found


def test_a_sandbox_container_carries_the_labels_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = create_args(monkeypatch, DockerSandbox("image", labels=LABELS))
    assert labelled(args) == ALL


def test_a_sandbox_without_labels_is_created_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    assert labelled(create_args(monkeypatch, DockerSandbox("image"))) == ["relay.sandbox=1"]


def test_the_environments_give_the_sandboxes_they_build_the_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boxes = Sandboxes(build=lambda dockerfile, name, seconds, args: f"{name}:test", labels=LABELS)
    assert labelled(create_args(monkeypatch, boxes.get("lean@4.36.0"))) == ALL


def test_the_sandbox_gives_its_gateway_the_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, object]] = []

    class StopError(Exception):
        pass

    def spy(image: str, port: int, labels: object = None) -> None:
        seen.append((image, labels))
        raise StopError

    monkeypatch.setattr(container, "gateway", spy)
    with pytest.raises(StopError), DockerSandbox("image", labels=LABELS).network(5):
        pass
    assert seen == [("image", LABELS)]


def test_the_internal_gateway_labels_its_network_and_its_forwarder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def engine(*args: str, **options: object) -> str:
        seen.append(list(args))
        return ""

    monkeypatch.setattr(sandbox_net, "docker", engine)
    monkeypatch.setattr(sandbox_net, "_ready", lambda forwarder: None)
    with sandbox_net._internal_gateway("image", 1, LABELS):
        pass
    (network,) = [args for args in seen if args[:2] == ["network", "create"]]
    (forwarder,) = [args for args in seen if args[0] == "create"]
    assert labelled(network) == ALL
    assert labelled(forwarder) == ALL


def test_the_socket_gateway_labels_its_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def engine(*args: str, **options: object) -> str:
        seen.append(list(args))
        if args[0] == "start":
            raise SandboxError("docker start failed: stop here")
        return ""

    monkeypatch.setattr(sandbox_net, "docker", engine)
    with tempfile.TemporaryDirectory(prefix="rp-") as short:
        monkeypatch.setattr(tempfile, "tempdir", short)
        with (
            pytest.raises(SandboxError, match="stop here"),
            sandbox_net._socket_gateway("image", 1, LABELS),
        ):
            pass
    (holder,) = [args for args in seen if args[0] == "create"]
    assert labelled(holder) == ALL


def test_the_gateway_passes_its_labels_to_the_mode_it_chooses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[object] = []

    class Chosen:
        def __init__(self, image: str, port: int, labels: object) -> None:
            seen.append(labels)

        def __enter__(self) -> str:
            return "net"

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(sandbox_net, "mode", lambda: "internal")
    monkeypatch.setattr(sandbox_net, "_internal_gateway", Chosen)
    with sandbox_net.gateway("image", 1, LABELS):
        pass
    assert seen == [LABELS]

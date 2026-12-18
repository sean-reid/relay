"""The orphan sweep: the arguments it gives docker and what it does with the answers."""

import pytest

from relay_controller import orphans
from relay_controller.dockerio import SandboxError
from relay_controller.orphans import Swept, remove_instance, sweep
from relay_controller.sandbox_labels import INSTANCE, STORE

MINE = "a" * 16
OTHER = "b" * 16
HERE = "1" * 32
ELSEWHERE = "2" * 32


class Engine:
    """A stand-in for docker that lists what it holds and records what it is told to remove."""

    def __init__(self, containers: list[str], networks: list[str]) -> None:
        self.containers, self.networks = containers, networks
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        self.calls.append(args)
        if args[0] == "ps":
            return "\n".join(self.containers)
        if args[:2] == ("network", "ls"):
            return "\n".join(self.networks)
        return args[-1]


def row(name: str, state: str, store: str, instance: str) -> str:
    return "\t".join([name, state, store, instance])


def test_the_sweep_lists_by_label_and_removes_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = Engine(
        [row("c1", "exited", MINE, ELSEWHERE), row("c2", "running", MINE, HERE)],
        [row("n1", "", MINE, ELSEWHERE)],
    )
    monkeypatch.setattr(orphans, "docker", engine)
    assert sweep(MINE, HERE, all_states=False) == Swept(1, 1, 0)
    listing = [call for call in engine.calls if call[0] in ("ps", "network") and "--filter" in call]
    assert len(listing) == 2
    assert all(call[call.index("--filter") + 1] == "label=relay.sandbox=1" for call in listing)
    assert ("rm", "--force", "--volumes", "c1") in engine.calls
    assert ("network", "rm", "n1") in engine.calls
    assert not any("c2" in call for call in engine.calls if call[0] == "rm")


def test_a_removal_that_raises_is_not_counted_and_the_rest_are_still_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine(
        [row("c1", "exited", MINE, ELSEWHERE), row("c2", "exited", MINE, ELSEWHERE)],
        [row("n1", "", MINE, ELSEWHERE)],
    )

    def wedged(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[:3] == ("rm", "--force", "--volumes") and args[-1] == "c1":
            raise SandboxError("docker rm failed: timed out")
        return engine(*args, check=check, timeout=timeout)

    monkeypatch.setattr(orphans, "docker", wedged)
    assert sweep(MINE, HERE, all_states=True) == Swept(1, 1, 0)
    assert ("rm", "--force", "--volumes", "c2") in engine.calls
    assert ("network", "rm", "n1") in engine.calls


@pytest.mark.parametrize(
    ("store", "instance"),
    [("", HERE), ("abc", HERE), ("A" * 16, HERE), ("g" * 16, HERE), (MINE + "0", HERE), (MINE, "")],
)
def test_a_sweep_without_a_proper_store_or_instance_is_refused_before_docker_is_asked(
    monkeypatch: pytest.MonkeyPatch, store: str, instance: str
) -> None:
    engine = Engine([], [])
    monkeypatch.setattr(orphans, "docker", engine)
    for everything in (False, True):
        with pytest.raises(ValueError, match="store label"):
            sweep(store, instance, all_states=everything)
    assert engine.calls == []


@pytest.mark.parametrize("everything", [False, True])
@pytest.mark.parametrize("store", [MINE, OTHER])
def test_an_unlabelled_object_is_never_removed(
    monkeypatch: pytest.MonkeyPatch, store: str, everything: bool
) -> None:
    engine = Engine(
        [row("bare", "exited", "", ""), row("half", "exited", "", ELSEWHERE)],
        [row("net", "", "", "")],
    )
    monkeypatch.setattr(orphans, "docker", engine)
    assert sweep(store, HERE, all_states=everything) == Swept(0, 0, 3)
    assert not any(call[0] == "rm" or call[:2] == ("network", "rm") for call in engine.calls)


def test_a_listing_that_fails_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: str, **options: object) -> str:
        raise SandboxError("docker ps failed: no daemon")

    monkeypatch.setattr(orphans, "docker", refuse)
    with pytest.raises(SandboxError):
        sweep(MINE, HERE, all_states=True)


def test_the_listing_templates_name_the_two_labels() -> None:
    for template in (orphans.CONTAINERS, orphans.NETWORKS):
        assert STORE in template
        assert INSTANCE in template


def test_removing_an_instance_takes_its_running_containers_and_leaves_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine(
        [
            row("c1", "running", MINE, HERE),
            row("c2", "created", MINE, HERE),
            row("c3", "running", MINE, ELSEWHERE),
            row("c4", "running", OTHER, HERE),
            row("c5", "running", "", ""),
        ],
        [row("n1", "", MINE, HERE), row("n2", "", MINE, ELSEWHERE)],
    )
    monkeypatch.setattr(orphans, "docker", engine)
    assert remove_instance(MINE, HERE) == Swept(2, 1, 0)
    removed = [call[-1] for call in engine.calls if call[:3] == ("rm", "--force", "--volumes")]
    assert removed == ["c1", "c2"]
    assert ("network", "rm", "n1") in engine.calls
    assert ("network", "rm", "n2") not in engine.calls


@pytest.mark.parametrize(("store", "instance"), [("abc", HERE), (MINE, "")])
def test_removing_an_instance_without_a_proper_label_is_refused_before_docker_is_asked(
    monkeypatch: pytest.MonkeyPatch, store: str, instance: str
) -> None:
    engine = Engine([], [])
    monkeypatch.setattr(orphans, "docker", engine)
    with pytest.raises(ValueError, match="store label"):
        remove_instance(store, instance)
    assert engine.calls == []

"""The orphan sweep: the arguments it gives docker and what it does with the answers."""

import pytest

from relay_controller import orphans
from relay_controller.dockerio import SandboxError
from relay_controller.orphans import Swept, sweep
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


def test_a_failed_removal_is_not_counted_and_does_not_stop_the_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine(
        [row("c1", "exited", MINE, ELSEWHERE), row("c2", "exited", MINE, ELSEWHERE)], []
    )

    def flaky(*args: str, **options: object) -> str:
        if args[:2] == ("rm", "--force") and args[-1] == "c1":
            return ""
        return engine(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(orphans, "docker", flaky)
    assert sweep(MINE, HERE, all_states=True) == Swept(1, 0, 0)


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

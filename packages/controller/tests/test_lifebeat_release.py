"""The release the loop runs is recorded once, apart from the beat, and never at the beat's cost."""

from datetime import UTC, datetime
from typing import Any

from relay_controller.heartbeat import Heartbeat
from relay_controller.lifebeat import LifeBeats
from relay_domain.running_release import RunningRelease

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class Lifecycle:
    def __init__(self, failures: int = 0) -> None:
        self.beats: list[Any] = []
        self.recorded: list[RunningRelease] = []
        self.failures = failures

    def beat(self, beat: Any) -> None:
        self.beats.append(beat)

    def running_slots(self, running: Any) -> None:
        pass

    def running(self, release: RunningRelease) -> None:
        if self.failures:
            self.failures -= 1
            raise OSError("no")
        self.recorded.append(release)


def heartbeat(cycle: int) -> Heartbeat:
    return Heartbeat(
        at=NOW, pid=1, host="box", cycle=cycle, last="working", limit_seconds=60, started_at=NOW
    )


def test_the_release_is_written_once_and_a_failed_write_is_told_once_and_tried_again() -> None:
    store, said = Lifecycle(failures=2), list[str]()
    beats = LifeBeats(store, lambda: NOW, said.append, "0123abc")  # type: ignore[arg-type]
    for cycle in range(5):
        beats(heartbeat(cycle))
    assert len(store.beats) == 5
    assert len(said) == 1
    assert [r.release for r in store.recorded] == ["0123abc"]


def test_without_a_release_nothing_is_recorded() -> None:
    store = Lifecycle()
    LifeBeats(store, lambda: NOW, print)(heartbeat(1))  # type: ignore[arg-type]
    assert store.recorded == []
    assert len(store.beats) == 1

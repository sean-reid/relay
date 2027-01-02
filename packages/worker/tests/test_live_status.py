"""The live record of an attempt: when it is written, and how it ends."""

import json
import logging
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from scripted import ScriptedSandbox, writes

from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.progress import (
    REPEAT_EVERY,
    WRITE_EVERY,
    CallKind,
    Diffstat,
    LiveStatus,
    LiveStep,
    ToolCall,
)
from relay_gateway.serve import Progress
from relay_worker import SdkWorker, live
from relay_worker.live import Following, LiveWatch

START = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
EVERY = WRITE_EVERY.total_seconds()


class Clock:
    def __init__(self) -> None:
        self.seconds = 0.0
        self.found = Progress(requests=0, nanos=0, calling=False)
        self.saved: list[LiveStatus] = []

    def watch(
        self,
        save: Callable[[LiveStatus], None] | None = None,
        look: Callable[[], tuple[Diffstat | None, tuple[ToolCall, ...]]] | None = None,
    ) -> LiveWatch:
        return LiveWatch(
            save or self.saved.append,
            lambda: self.found,
            run_id="run-0001",
            task_id="api",
            attempt=1,
            step=LiveStep.WORKING,
            clock=lambda: START + timedelta(seconds=self.seconds),
            monotonic=lambda: self.seconds,
            look=look,
        )


def test_a_change_is_written_at_most_once_an_interval() -> None:
    clock = Clock()
    watch = clock.watch()
    for second in range(int(EVERY) * 3):
        clock.seconds = second
        clock.found = Progress(requests=second, nanos=second, calling=False)
        watch.tick()
    assert [status.requests for status in clock.saved] == [0, EVERY, EVERY * 2]


def test_nothing_new_is_not_written_until_it_is_time_to_say_so_again() -> None:
    clock = Clock()
    watch = clock.watch()
    repeat = int(REPEAT_EVERY.total_seconds())
    for second in range(repeat * 2 + 1):
        clock.seconds = second
        watch.tick()
    assert [status.at for status in clock.saved] == [
        START,
        START + REPEAT_EVERY,
        START + REPEAT_EVERY * 2,
    ]


def test_the_last_write_holds_what_was_spent_after_the_last_look() -> None:
    clock = Clock()
    watch = clock.watch()
    watch.tick()
    clock.found = Progress(requests=1, nanos=7, calling=False)
    watch.finish()
    last = clock.saved[-1]
    assert (last.step, last.requests, last.spent_nanos) == (LiveStep.FINISHED, 1, 7)


def test_the_last_request_is_when_a_call_was_seen_to_start_or_end() -> None:
    clock = Clock()
    watch = clock.watch()
    watch.tick()
    for second, found in (
        (20, Progress(requests=1, nanos=0, calling=True)),
        (40, Progress(requests=1, nanos=0, calling=True)),
        (60, Progress(requests=1, nanos=7, calling=False)),
        (80, Progress(requests=1, nanos=7, calling=False)),
    ):
        clock.seconds, clock.found = second, found
        watch.tick()
    at = [
        None if status.last_request_at is None else (status.last_request_at - START).seconds
        for status in clock.saved
    ]
    assert at == [None, 20, 60]
    assert [status.calling for status in clock.saved] == [False, True, False]


def test_a_store_that_fails_is_logged_once_and_asked_again_no_sooner(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    asked: list[float] = []

    def refuse(status: LiveStatus) -> None:
        asked.append(clock.seconds)
        raise OSError("a path that must not be logged")

    watch = clock.watch(refuse)
    with caplog.at_level(logging.WARNING, "relay_worker"):
        for second in range(int(REPEAT_EVERY.total_seconds()) * 2):
            clock.seconds = second
            clock.found = Progress(requests=second, nanos=0, calling=False)
            watch.tick()
        watch.finish()
    assert len(asked) <= int(REPEAT_EVERY.total_seconds()) * 2 / EVERY + 1
    assert [record.getMessage() for record in caplog.records] == [
        "the live status was not written: OSError"
    ]


@pytest.mark.parametrize("error", [None, RuntimeError, KeyboardInterrupt])
def test_the_thread_writes_finished_and_ends_however_the_block_does(
    error: type[BaseException] | None,
) -> None:
    clock = Clock()
    try:
        with Following(clock.watch(), sample_seconds=0.01) as following:
            following.start()
            if error is not None:
                raise error
    except (RuntimeError, KeyboardInterrupt):
        pass
    assert clock.saved[-1].step is LiveStep.FINISHED
    assert not [thread for thread in threading.enumerate() if thread.name == "live-status"]


def _steps(saved: list[LiveStatus]) -> list[LiveStep]:
    return [status.step for status in saved]


def test_an_attempt_says_it_is_working_and_then_that_it_finished(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    saved: list[LiveStatus] = []
    make_worker(ScriptedSandbox(writes()), live=saved.append).work(assignment)
    assert _steps(saved) == [LiveStep.WORKING, LiveStep.FINISHED]
    assert (saved[0].run_id, saved[0].task_id, saved[0].attempt) == (
        assignment.run_id,
        assignment.task.id,
        assignment.number,
    )


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_an_attempt_cut_short_leaves_finished(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    error: type[BaseException],
) -> None:
    saved: list[LiveStatus] = []

    def break_off(tree: Path, out: Path) -> int | None:
        raise error("cut")

    with pytest.raises(error):
        make_worker(ScriptedSandbox(break_off), live=saved.append).work(assignment)
    assert _steps(saved)[-1] is LiveStep.FINISHED


def test_an_attempt_that_crashes_leaves_finished(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    saved: list[LiveStatus] = []
    with pytest.raises(WorkerCrashError):
        make_worker(ScriptedSandbox(lambda tree, out: 1), live=saved.append).work(assignment)
    assert _steps(saved)[-1] is LiveStep.FINISHED


def test_a_store_that_cannot_be_written_does_not_fail_the_attempt(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    def refuse(status: LiveStatus) -> None:
        raise OSError("no room")

    result = make_worker(ScriptedSandbox(writes()), live=refuse).work(assignment)
    assert result.candidate_commit is not None


def test_a_thread_that_never_started_is_stopped_without_complaint() -> None:
    clock = Clock()
    with Following(clock.watch()):
        pass
    assert clock.saved == []


@pytest.mark.parametrize(("call", "step"), [("plan", "planning"), ("review", "reviewing")])
def test_an_attempt_says_which_step_it_is(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, call: str, step: str
) -> None:
    saved: list[LiveStatus] = []
    worker = make_worker(ScriptedSandbox(lambda tree, out: 1), live=saved.append)
    with pytest.raises(WorkerCrashError):
        getattr(worker, call)(assignment)
    assert saved[0].step == step


def containers(
    monkeypatch: pytest.MonkeyPatch, behave: Callable[[Path, Path], None]
) -> DockerSandbox:
    """A real sandbox whose container is `behave`, given the copy and the output directory."""

    @contextmanager
    def network(self: DockerSandbox, port: int | None) -> Iterator[None]:
        yield None

    def launch(self: DockerSandbox, argv: Any, mounts: Any, *rest: Any) -> Finished:
        at = {mount.target: mount.source for mount in mounts}
        behave(at["/work"], at["/relay/out"])
        return Finished(0)

    monkeypatch.setattr(DockerSandbox, "network", network)
    monkeypatch.setattr(DockerSandbox, "_launch", launch)
    return DockerSandbox("image")


STAT = Diffstat(files=1, added=2, removed=0)
CALLS = (ToolCall(kind=CallKind.RUN, text="ran npm test"),)


def test_activity_is_looked_at_once_an_interval_and_cleared_at_the_end() -> None:
    clock = Clock()
    looks: list[float] = []

    def look() -> tuple[Diffstat | None, tuple[ToolCall, ...]]:
        looks.append(clock.seconds)
        return STAT, CALLS

    watch = clock.watch(look=look)
    for second in range(int(EVERY) * 2 + 1):
        clock.seconds = second
        watch.tick()
    watch.finish()
    assert looks == [0, EVERY, EVERY * 2]
    assert (clock.saved[0].diff, clock.saved[0].calls) == (STAT, CALLS)
    assert (clock.saved[-1].diff, clock.saved[-1].calls) == (None, ())


def test_a_look_that_fails_does_not_stop_the_status(caplog: pytest.LogCaptureFixture) -> None:
    clock = Clock()

    def look() -> tuple[Diffstat | None, tuple[ToolCall, ...]]:
        raise OSError("a path that must not be logged")

    watch = clock.watch(look=look)
    with caplog.at_level(logging.WARNING, "relay_worker"):
        watch.tick()
    assert len(clock.saved) == 1
    assert [record.getMessage() for record in caplog.records] == [
        "the live status was not written: OSError"
    ]


def test_an_attempt_writes_what_its_session_has_changed_and_done(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live, "WRITE_EVERY", timedelta(0))
    monkeypatch.setattr(live, "SAMPLE_SECONDS", 0.01)
    saved: list[LiveStatus] = []
    held: list[str] = []

    def behave(tree: Path, out: Path) -> None:
        token = (out / "attempt-token").read_text()
        held.append(token)
        writes()(tree, out)
        calls = {"calls": [{"tool": "Bash", "argument": f"echo {token}"}]}
        (out / "progress.json").write_text(json.dumps(calls))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any(s.diff and s.diff.files for s in saved):
            time.sleep(0.01)

    make_worker(containers(monkeypatch, behave), live=saved.append).work(assignment)
    diff = next(s.diff for s in saved if s.diff and s.diff.files)
    assert [each.path for each in diff.paths] == ["src/reach.txt"]
    (call,) = saved[-2].calls
    assert held[0] not in call.text
    assert call.text == "ran echo …"
    assert (saved[-1].step, saved[-1].diff, saved[-1].calls) == (LiveStep.FINISHED, None, ())


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize("stopped", [False, True])
def test_an_interrupted_attempt_leaves_no_diffstat_directory(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: type[BaseException],
    stopped: bool,
) -> None:
    monkeypatch.setattr(live, "WRITE_EVERY", timedelta(0))
    monkeypatch.setattr(live, "SAMPLE_SECONDS", 0.01)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    saved: list[LiveStatus] = []
    made: list[str] = []

    def behave(tree: Path, out: Path) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any(status.diff for status in saved):
            time.sleep(0.01)
        made.extend(path.name for path in scratch.glob("relay-diffstat-*"))
        raise error("cut")

    worker = make_worker(
        containers(monkeypatch, behave), live=saved.append, host_stopped=lambda: stopped
    )
    with pytest.raises(error, match="cut"):
        worker.work(assignment)
    assert made
    assert list(scratch.glob("relay-diffstat-*")) == []

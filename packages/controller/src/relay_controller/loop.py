"""The controller process: work every live run one step at a time and publish the ones that pass."""

import contextlib
import fcntl
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from relay_controller.autopublish import AUTOMATIC
from relay_controller.busy import RunBusyError
from relay_controller.candidate_scan import CandidateScan
from relay_controller.channels import Channel
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.enduring import MAX_BACKOFF, backoff, notice_due, wake
from relay_controller.heartbeat import Beacon
from relay_controller.heartbeat_limits import CarryLimits
from relay_controller.held import deadline_with, hold_spans
from relay_controller.holds import Hold, deferred_until, stop_pending
from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_controller.local import carry
from relay_controller.loop_control import Owner, control_key
from relay_controller.loop_due import month_of, with_stop_due
from relay_controller.loop_listing import list_runs
from relay_controller.loop_state import LoopState
from relay_controller.loop_steps import RunView, Step, choose
from relay_controller.loop_view import Viewer, reached_publishing
from relay_controller.notices import Notice, Notifier
from relay_controller.notifying import Telling
from relay_controller.publisher import Done, Outcome, Publisher, Retry, RetryAfter, Stuck
from relay_controller.session import ControllerError
from relay_controller.worker import Worker
from relay_controller.workspace import Workspace
from relay_domain.events import StaleVersionError
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, is_terminal
from relay_domain.work import NOT_HELD, Due, Why, next_work
from relay_store.backend import Backend
from relay_store.errors import NotPublishingError
from relay_store.evidence import EvidenceStore
from relay_store.records import sort_key

__all__ = ["run_loop"]

DEFAULT_INTERVAL = 15.0
STEP_REASON = "this run keeps failing in the controller"
CONTROL_REASON = "applying the owner's request for this run keeps failing"
PUBLISH_REASON = "publishing keeps failing for reasons that may pass"
STUCK_REASON = "publishing cannot go on until the owner or the repository changes"
PUBLISH_NOTICE_AFTER = 2
DAMAGED_REASON = "this run's record cannot be read, so the controller leaves it alone"


def _log(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


@contextlib.contextmanager
def _held(path: Path) -> Iterator[None]:
    """The loop lock: a second loop on the store fails at once. The lock dies with the process."""
    with path.open("ab") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControllerError(
                f"another controller loop is already working this store ({path} is held)"
            ) from None
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


@dataclass
class _Cycle:
    progress: bool = False
    wakes: list[datetime] = field(default_factory=list)
    last: str = "nothing to do"
    listed: bool = True
    live: set[str] = field(default_factory=set)
    views: dict[str, tuple[RunRecord, RunView]] = field(default_factory=dict)
    stale: set[str] = field(default_factory=set)


def run_loop(
    backend: Backend,
    make_worker: Callable[[Workspace], Worker],
    *,
    publisher: Publisher,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    notifier: Notifier,
    stop: Callable[[], bool],
    runner: CheckRunner = LOCAL,
    candidate_scan: CandidateScan | None = None,
    evidence: EvidenceStore | None = None,
    identity: CommitIdentity = PLACEHOLDER,
    scripted: bool = False,
    once: bool = False,
    interval: float = DEFAULT_INTERVAL,
    say: Callable[[str], None] = _log,
    before_carry: Callable[[RunRecord, datetime], Hold | None] | None = None,
    channel: Channel | None = None,
) -> int:
    """Work the store's live runs until `stop()` is true, or for one cycle with `once`.

    Each cycle gives every run that is not finished at most one step, in submission order:
    one attempt, or filing or making a publish request. The loop sleeps through `sleep` until
    the next thing is due, at most `interval` seconds. A step that raises backs its run off and
    never stops the loop. `before_carry` may hold a run back from its next carry until a time;
    a run a carry would stop for its deadline is carried regardless, and a hook that
    raises fails that run's step. With a `channel` the loop tells the owner's phone what needs
    him, once each, at most two messages a cycle. Returns 0 after a clean stop; a second loop
    on the store, or an unreadable state file, raises `ControllerError`.
    """
    if not 0 < interval < float("inf"):
        raise ControllerError("the interval must be more than zero seconds")
    with _held(backend.scratch.loop_lock()):
        state = LoopState.open(
            backend.scratch.root, clock(), lambda: _latest_publishing(backend), say
        )
        loop = _Loop(
            backend,
            state,
            make_worker,
            publisher,
            clock,
            notifier,
            stop,
            runner,
            candidate_scan,
            evidence or backend.evidence,
            identity,
            scripted,
            say,
            before_carry,
            channel,
        )
        while True:
            cycle = loop.cycle()
            pause = 0.0 if once else _pause(cycle, clock(), interval)
            loop.rest(pause)
            if once or stop():
                break
            if pause > 0:
                sleep(pause)
            if stop():
                break
        loop.beacon.stopped(loop.cycles, loop.last)
        return 0


def _latest_publishing(backend: Backend) -> datetime | None:
    """The latest time any run in the store entered publishing, for the first start's cutover."""
    runs, _ = list_runs(backend)
    moves = [
        when
        for run in runs
        if run.state is RunState.PUBLISHING
        and (when := reached_publishing(backend.records, run.run_id)) is not None
    ]
    return max(moves, default=None)


def _delay(outcome: Outcome) -> Callable[[int], timedelta]:
    """How long to wait after the `count`th failure in a row."""
    if isinstance(outcome, RetryAfter):
        return lambda count: timedelta(seconds=outcome.seconds)
    if isinstance(outcome, Stuck):
        return lambda count: MAX_BACKOFF
    return backoff


def _pause(cycle: _Cycle, now: datetime, interval: float) -> float:
    """Zero after a cycle that did something, else until the next thing is due, at most `interval`."""
    if cycle.progress:
        return 0.0
    due = min(cycle.wakes, default=None)
    return interval if due is None else min(max((due - now).total_seconds(), 0.0), interval)


class _Loop:
    def __init__(
        self,
        backend: Backend,
        state: LoopState,
        make_worker: Callable[[Workspace], Worker],
        publisher: Publisher,
        clock: Callable[[], datetime],
        notifier: Notifier,
        stop: Callable[[], bool],
        runner: CheckRunner,
        candidate_scan: CandidateScan | None,
        evidence: EvidenceStore,
        identity: CommitIdentity,
        scripted: bool,
        say: Callable[[str], None],
        before_carry: Callable[[RunRecord, datetime], Hold | None] | None = None,
        channel: Channel | None = None,
    ) -> None:
        self.backend = backend
        self.state = state
        self.make_worker = make_worker
        self.publisher = publisher
        self.clock = clock
        self.notifier = notifier
        self.stop = stop
        self.runner = runner
        self.candidate_scan = candidate_scan
        self.evidence = evidence
        self.identity = identity
        self.scripted = scripted
        self.say = say
        self.before_carry = before_carry
        self.viewer = Viewer(backend, state)
        self.owner = Owner(
            backend,
            state,
            evidence,
            notifier,
            clock,
            lambda run_id, reason: self._tell_id(run_id, reason, 1, clock()),
        )
        self.telling = Telling(
            backend, channel, state, notifier, clock, say, lambda: self.owner.paused, self.viewer
        )
        self.idle: dict[str, tuple[datetime, datetime, tuple[object, ...]]] = {}
        self.damaged: set[str] = set()
        self.cycles = 0
        self.last = "starting"
        self.beacon = Beacon(backend.scratch.root, clock, say, os.getpid())
        self.carry_limits = CarryLimits(backend.inputs)

    def cycle(self) -> _Cycle:
        self.cycles += 1
        done = _Cycle(last=self.last)
        self.telling.begin()
        try:
            runs = self._live(done)
        except Exception as error:
            self.say(f"loop: the runs could not be listed ({type(error).__name__})")
            done.last = "the runs could not be listed"
            done.listed = False
            self.last = done.last
            return done
        done.live = {run.run_id for run in runs}
        for run in runs:
            if self.stop():
                break
            self._visit(run, done)
            self.telling.visited(run.run_id)
        self.telling.send()
        self.last = done.last
        return done

    def _live(self, done: _Cycle) -> list[RunRecord]:
        listed, damaged = list_runs(self.backend)
        runs = sorted((run for run in listed if not is_terminal(run.state)), key=sort_key)
        live = {run.run_id for run in runs}
        self.state.retry()
        self.state.keep(live | {control_key(run_id) for run_id in live})
        self.owner.begin(live)
        self.idle = {run_id: held for run_id, held in self.idle.items() if run_id in live}
        self.damaged &= set(damaged)
        for run_id in damaged:
            if run_id not in self.damaged:
                self.damaged.add(run_id)
                self._tell_id(run_id, DAMAGED_REASON, 1, self.clock())
        self.telling.listed(listed, damaged)
        return runs

    def _visit(self, run: RunRecord, done: _Cycle) -> None:
        controlling = False
        try:
            run = self.backend.records.run(run.run_id)
            now = self.clock()
            view = self.owner.view(
                self.viewer.view(run, now, self._idle_until(run.run_id, now)), run
            )
            done.views[run.run_id] = (run, view)
            choice = choose(view, self.state.cutover_at, now)
            if choice.wake is not None:
                done.wakes.append(choice.wake)
            if choice.step is Step.WAIT:
                return
            if choice.step is Step.CARRY and (hold := self._held(run, now, done)) is not None:
                done.views[run.run_id] = (run, replace(view, carry_held_until=hold))
                return
            if choice.step in (Step.REQUEST, Step.PUBLISH) and self.owner.holding():
                return
            controlling = choice.step is Step.CONTROL
            done.stale.add(run.run_id)
            done.last = f"{choice.step.value} {run.run_id}"
            self.say(f"loop: {done.last}")
            self.beacon.step(
                self.cycles, done.last, choice.step, run.run_id, lambda: self.carry_limits.of(run)
            )
            done.progress |= self._step(choice.step, run, done)
        except RunBusyError:
            done.last = f"skipped {run.run_id}, held by another controller"
        except Exception as error:
            done.stale.add(run.run_id)
            done.progress |= self._broke(run, error, controlling)
            self._wake_for_backoff(run, controlling, done)

    def _wake_for_backoff(self, run: RunRecord, controlling: bool, done: _Cycle) -> None:
        """Add the end of the backoff a failed step just set to the cycle's wakes."""
        try:
            step = self.state.step(control_key(run.run_id) if controlling else run.run_id)
        except Exception:
            return
        if step is not None and step.not_before is not None:
            done.wakes.append(step.not_before)

    def _held(self, run: RunRecord, now: datetime, done: _Cycle) -> datetime | None:
        """When the caller's hook lets this run be carried again, or None if it does not hold it."""
        if self.before_carry is None or stop_pending(self.backend, run, now, self.owner.store):
            return None
        self.beacon.hold(self.cycles, done.last, run.run_id)
        hold = self.before_carry(run, now)
        if hold is None or hold.until <= now:
            return None
        done.wakes.append(deferred_until(hold, self.backend, run, now, self.owner.store))
        done.last = f"held {run.run_id}: {hold.reason}"
        return hold.until

    def due(self, done: _Cycle) -> Due | None:
        """Whether any run has work now, and when it next will, from the views `done` holds.

        It re-reads the store's control, so every view takes its pause from that read. A run that
        stepped or whose step failed is viewed again, which can heal a question and notify; the
        rest are not read. A listed run with no view, because its visit failed or `stop()` cut
        the cycle short, counts as work, since the next cycle visits it. A run submitted after
        the cycle's listing is not in it. A store error raises. None when the cycle could not
        list the runs. A run that stepped is judged without the caller's hook, which is asked
        only as a carry is about to start.
        """
        if not done.listed:
            return None
        if done.live - done.views.keys():
            return Due(True, None, Why.WORK)
        now = self.clock()
        self.owner.holding()
        month = month_of(self.owner.store, now) if self.before_carry is not None else NOT_HELD
        views = []
        for run_id, (record, view) in done.views.items():
            if run_id in done.stale:
                record = self.backend.records.run(run_id)
                if is_terminal(record.state):
                    continue
                view = self.viewer.view(record, now, self._idle_until(run_id, now))
                view = self.owner.view(view, record)
            view = replace(view, store_paused=self.owner.paused)
            if month.holding(now):
                view = with_stop_due(self.backend, record, view, now, self.owner.store)
            views.append(view)
        return next_work(views, self.state.cutover_at, now, month)

    def _step(self, step: Step, run: RunRecord, done: _Cycle) -> bool:
        if step is Step.CONTROL:
            return self.owner.settle(run)
        if step is Step.CARRY:
            return self._carry(run, done)
        if step is Step.REQUEST:
            return self._request(run)
        return self._publish(run, done)

    def _idle_until(self, run_id: str, now: datetime) -> datetime | None:
        """When an idle run may next be carried; none once it, its tasks, or its questions moved."""
        held = self.idle.get(run_id)
        if held is None or not held[0] <= now or held[2] != self._mark(run_id):
            return None
        return held[1]

    def _mark(self, run_id: str) -> tuple[object, ...]:
        records = self.backend.records
        return (
            records.run(run_id).version,
            tuple((task.task_id, task.version) for task in records.tasks(run_id)),
            tuple((q.question_id, q.pending) for q in records.questions(run_id)),
        )

    def _carry(self, run: RunRecord, done: _Cycle) -> bool:
        before = self._mark(run.run_id)
        record = carry(
            self.backend.records,
            self.backend.inputs,
            self.backend.scratch,
            run.run_id,
            self.make_worker,
            self.clock,
            self.runner,
            self.identity,
            self.candidate_scan,
            self.scripted,
            self.evidence,
            enduring=True,
            notifier=self.notifier,
            pace=lambda _: True,
            control=self.backend.control,
        )
        self.state.step_ok(run.run_id)
        moved = self._mark(run.run_id) != before
        self.idle.pop(run.run_id, None)
        if not moved and record.state is RunState.RUNNING:
            self._rest(record, done)
        return moved

    def _rest(self, run: RunRecord, done: _Cycle) -> None:
        """Skip a running run whose tasks all back off until the first can start or it expires."""
        now = self.clock()
        due = wake(self.backend.records, run.run_id, now)
        if due is None:
            return
        manifest = self.backend.inputs.manifest(run.input_revision)
        questions = self.backend.records.questions(run.run_id)
        held = hold_spans(self.backend.records, run.run_id, self.owner.store, now)
        expiry = deadline_with(
            run.submitted_at, manifest.execution.deadline_hours, questions, now, held
        )
        self.idle[run.run_id] = (now, min(due, expiry), self._mark(run.run_id))
        done.wakes.append(min(due, expiry))

    def _request(self, run: RunRecord) -> bool:
        try:
            self.backend.records.request_publish(run, AUTOMATIC, self.clock())
        except (StaleVersionError, NotPublishingError):
            return False
        self.state.step_ok(run.run_id)
        return True

    def _publish(self, run: RunRecord, done: _Cycle) -> bool:
        request = self.viewer.current_request(run)
        if request is None:
            return False
        outcome = self.publisher.publish(run, request)
        self.state.step_ok(run.run_id)
        if isinstance(outcome, Done):
            self.state.publish_ok(run.run_id)
            return True
        now = self.clock()
        count, not_before, stuck = self._failed_publish(run, request.requested_at, now, outcome)
        done.wakes.append(not_before)
        if isinstance(outcome, Stuck):
            if stuck:
                self._tell(run, STUCK_REASON, count, now)
        elif isinstance(outcome, Retry) and notice_due(count, PUBLISH_NOTICE_AFTER):
            self._tell(run, PUBLISH_REASON, count, now)
        return False

    def _failed_publish(
        self, run: RunRecord, request_at: datetime, now: datetime, outcome: Outcome
    ) -> tuple[int, datetime, bool]:
        failed = self.state.publish_failed(
            run.run_id, request_at, now, _delay(outcome), isinstance(outcome, Stuck)
        )
        return failed.count, failed.not_before, failed.newly_stuck

    def _broke(self, run: RunRecord, error: Exception, controlling: bool = False) -> bool:
        """Back the run off after a step raised, and tell the owner at 1, 2, 4, 8 failures.

        Applying the owner's request backs off apart from the run's other steps, and its notice
        is a fixed sentence. A notice carries the error's type name, never its text; the text goes
        to `say` for a `ControllerError` only.
        """
        try:
            now = self.clock()
            failures = self.state.step_failed(
                control_key(run.run_id) if controlling else run.run_id, now
            )
            what = CONTROL_REASON if controlling else f"{STEP_REASON} ({type(error).__name__})"
            text = f": {error}" if isinstance(error, ControllerError) else ""
            self.say(f"loop: run {run.run_id} failed {failures.count} times; {what}{text}")
            if notice_due(failures.count, 0):
                self._tell(run, what, failures.count, now)
        except Exception as handling:
            self.say(f"loop: run {run.run_id} could not be backed off ({type(handling).__name__})")
        return False

    def _tell(self, run: RunRecord, reason: str, count: int, at: datetime) -> None:
        self._tell_id(run.run_id, reason, count, at)

    def _tell_id(self, run_id: str, reason: str, count: int, at: datetime) -> None:
        try:
            self.notifier.notify(Notice(run_id, "", reason, count, at))
        except Exception as error:
            self.say(f"loop: the notice for {run_id} was not delivered ({type(error).__name__})")

    def rest(self, pause: float) -> None:
        """After a cycle: say the loop sleeps for `pause`, or if it does not, that it is between steps."""
        if pause > 0:
            self.beacon.idle(self.cycles, self.last, pause)
        else:
            self.beacon.between(self.cycles, self.last)

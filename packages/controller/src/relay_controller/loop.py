"""The controller process: work every live run one step at a time and publish the ones that pass."""

import os
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta

from relay_controller.admission import Admission, Capacity, capacity_of_machine
from relay_controller.autopublish import AUTOMATIC
from relay_controller.busy import RunBusyError
from relay_controller.candidate_scan import CandidateScan
from relay_controller.channels import Channel
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.damage import Damage, Kind, cancellable, damage_kind, reason_of
from relay_controller.deps_types import Prepare
from relay_controller.enduring import MAX_BACKOFF, backoff, notice_due, wake
from relay_controller.heartbeat import Beacon, Heartbeat, boot_id
from relay_controller.heartbeat_limits import CarryLimits
from relay_controller.held import deadline_with, hold_spans
from relay_controller.holds import Hold, deferred_until, stop_pending
from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_controller.idling import IdleExit, Idling
from relay_controller.local import carry
from relay_controller.loop_control import Owner, control_key
from relay_controller.loop_cost import StepCosts
from relay_controller.loop_cycle import Cycle, Judged, exclusive, pause_after
from relay_controller.loop_due import month_of, with_stop_due
from relay_controller.loop_listing import list_runs
from relay_controller.loop_state import LoopState
from relay_controller.loop_steps import RunView, Step, choose
from relay_controller.loop_view import Viewer, reached_publishing
from relay_controller.notices import Notice, Notifier
from relay_controller.notifying import Telling
from relay_controller.publisher import Done, Late, Outcome, Publisher, Retry, RetryAfter, Stuck
from relay_controller.reclaim import Reclaimer
from relay_controller.session import ControllerError, RetryError
from relay_controller.slots import Finished, Slots
from relay_controller.worker import Worker
from relay_controller.workspace import Workspace
from relay_domain.control import Wanted
from relay_domain.events import StaleVersionError
from relay_domain.publishing import PublishRequest, late_problem, opened_late, unchecked_problem
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, is_terminal
from relay_domain.work import NOT_HELD, Due, Why, next_work
from relay_publish.publish import PullState, branch_name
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
POLL_SECONDS = 1.0


def _log(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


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
    idle: IdleExit | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    on_beat: Callable[[Heartbeat], None] | None = None,
    release: str = "",
    dependencies: Prepare | None = None,
    on_step_error: Callable[[str, Exception], bool] | None = None,
    max_concurrent: int = 1,
    capacity: Callable[[], Capacity] | None = None,
) -> int:
    """Work the store's live runs until `stop()` is true, or for one cycle with `once`.

    Each cycle gives every run that is not finished at most one step, in submission order:
    one attempt, or filing or making a publish request. An attempt runs in a slot of its own,
    so the loop goes on while it runs; a run has one step at a time, and a step starts only
    when `max_concurrent` and `capacity` (by default this machine's memory, CPUs and free disk,
    against what the run's environments weigh) leave room for it. A run that must wait for room
    is tried again when a step ends. After a stop, and after a `once` cycle, the steps running
    are waited for. With `max_concurrent` of one the loop carries each run itself and is
    blocked while it does, as it was before slots. The loop sleeps through `sleep` until
    the next thing is due, at most `interval` seconds. A step that raises backs its run off and
    never stops the loop. `before_carry` may hold a run back from its next carry until a time;
    a run a carry would stop for its deadline is carried regardless, and a hook that
    raises fails that run's step, and `on_step_error` hears the run and the error of a step that raised and returns True when it handled it, which skips the backoff. With a `channel` the loop tells the owner's phone what needs
    him, once each, at most two messages a cycle. Returns 0 after a clean stop; a second loop
    on the store, or an unreadable state file, raises `ControllerError`.

    With `idle` the loop returns `IDLE` once it has had nothing to do for as long as `idle` says,
    after `idle.flush` and a heartbeat marked stopped for idleness and `idle.record`; when that
    record cannot be written it returns `NOT_RECORDED` instead. `on_beat` hears every heartbeat
    the loop writes.
    """
    if not 0 < interval < float("inf"):
        raise ControllerError("the interval must be more than zero seconds")
    if max_concurrent < 1:
        raise ControllerError("max_concurrent must be at least one")
    with exclusive(backend.scratch.loop_lock()):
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
            on_beat,
            release,
            dependencies,
            on_step_error,
            Admission(capacity or capacity_of_machine(max_concurrent, backend.scratch.root)),
            monotonic,
            max_concurrent == 1,
        )
        idling = None if idle is None or once else Idling(idle, monotonic, say)
        while True:
            cycle = loop.cycle()
            if once:
                loop.settle(cycle)
            if idling is not None and not stop():
                cycle, sleeping = idling.check(loop, cycle)
                if sleeping is not None:
                    return idling.leave(loop, sleeping)
            pause = 0.0 if once else pause_after(cycle, clock(), interval)
            loop.rest(pause)
            if once or stop():
                break
            if pause > 0:
                loop.wait(pause, sleep)
            if stop():
                break
        loop.drain(Cycle())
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
        before_carry: Callable[[RunRecord, datetime], Hold | None] | None,
        channel: Channel | None,
        on_beat: Callable[[Heartbeat], None] | None,
        release: str,
        dependencies: Prepare | None,
        on_step_error: Callable[[str, Exception], bool] | None,
        admission: Admission,
        monotonic: Callable[[], float],
        serial: bool,
    ) -> None:
        self.serial = serial
        self.admission = admission
        self.monotonic = monotonic
        self.slots = Slots()
        self.costs = StepCosts(backend.inputs)
        self.on_step_error = on_step_error
        self.dependencies = dependencies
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
        self.damage = Damage.open(backend.scratch.root, say, release)
        for run_id in self.damage.dropped:
            state.step_ok(run_id)
        self.telling = Telling(
            backend,
            channel,
            state,
            notifier,
            clock,
            say,
            lambda: self.owner.paused,
            self.viewer,
            self.damage,
        )
        self.idle: dict[str, tuple[datetime, datetime, tuple[object, ...]]] = {}
        self.damaged: set[str] = set()
        self._looked: set[str] = set()
        self.cycles = 0
        self.last = "starting"
        self.beacon = Beacon(
            backend.scratch.root,
            clock,
            say,
            os.getpid(),
            started_at=clock(),
            boot=boot_id(),
            observer=on_beat,
        )
        self.carry_limits = CarryLimits(backend.inputs)
        self.reclaimer = Reclaimer(say)

    def cycle(self, only: set[str] | None = None) -> Cycle:
        """One pass over the live runs, or over those of `only`; the steps that ended since the
        last pass are taken first."""
        self.cycles += 1
        done = Cycle(last=self.last)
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
        self.admission.begin(done.live)
        self._reap(done)
        for run in runs:
            if self.stop():
                break
            if only is not None and run.run_id not in only:
                continue
            self._visit(run, done)
            self.telling.visited(run.run_id)
        self._announce()
        self.telling.send()
        self.last = done.last
        return done

    def _announce(self) -> None:
        """Tell the owner once of each run parked as damaged; the memory keeps that across a restart."""
        now = self.clock()
        for run_id, held in self.damage.untold().items():
            if self._tell_id(run_id, reason_of(held.kind, held.version, held.cancel), 1, now):
                self.damage.told(run_id)

    def _live(self, done: Cycle) -> list[RunRecord]:
        listed, damaged = list_runs(self.backend)
        self.reclaimer.sweep(self.backend.scratch, listed)
        runs = sorted((run for run in listed if not is_terminal(run.state)), key=sort_key)
        live = {run.run_id for run in runs}
        self.state.retry()
        self.state.keep(live | {control_key(run_id) for run_id in live})
        self.owner.begin(live)
        self.idle = {run_id: held for run_id, held in self.idle.items() if run_id in live}
        self.damaged &= set(damaged)
        now = self.clock()
        for run_id in self.damage.renew(now):
            self.state.step_ok(run_id)
        for run_id in damaged:
            self.damage.seen(run_id, None, Kind.UNREADABLE, now)
        self.damage.keep(live | set(damaged))
        for run_id in damaged:
            if run_id not in self.damaged:
                self.damaged.add(run_id)
                self._tell_id(run_id, DAMAGED_REASON, 1, self.clock())
        self.telling.listed(listed, damaged)
        return runs

    def _visit(self, run: RunRecord, done: Cycle) -> None:
        if run.run_id in self.slots:
            done.stale.add(run.run_id)
            return
        controlling = False
        try:
            run = self.backend.records.run(run.run_id)
            now = self.clock()
            held = self.damage.parked(run.run_id, run.version)
            if held is not None and held.kind is not Kind.CONTROL:
                self._parked_visit(run, now, done)
                return
            view = self.owner.view(
                self.viewer.view(run, now, self._idle_until(run.run_id, now)), run
            )
            if view.control_damaged:
                if held is None:
                    self.damage.seen(run.run_id, run.version, Kind.CONTROL, now, False)
            else:
                self.damage.clear_control(run.run_id)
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
            if choice.step is Step.CARRY and self._crowded(run, now, done):
                return
            controlling = choice.step is Step.CONTROL
            done.stale.add(run.run_id)
            done.last = f"{choice.step.value} {run.run_id}"
            self.say(f"loop: {done.last}")
            self.beacon.step(
                self.cycles, done.last, choice.step, run.run_id, lambda: self.carry_limits.of(run)
            )
            done.progress |= self._step(choice.step, run, done)
            self.damage.cleared(run.run_id)
        except RunBusyError:
            done.last = f"skipped {run.run_id}, held by another controller"
        except Exception as error:
            done.stale.add(run.run_id)
            self._failed(run, error, controlling, done)

    def _failed(self, run: RunRecord, error: Exception, controlling: bool, done: Cycle) -> None:
        if self._handled(run, error):
            return
        self.damage.failed(run.run_id, run.version, error, self.clock())
        done.progress |= self._broke(run, error, controlling)
        self._wake_for_backoff(run, controlling, done)

    def _crowded(self, run: RunRecord, now: datetime, done: Cycle) -> bool:
        """Whether the run's step must wait for room beside the steps running; if so, say why."""
        if self.serial:
            return False
        why = self.admission.decide(run.run_id, self.costs.of(run), self.slots.costs(), now)
        if why is None:
            return False
        done.crowded.add(run.run_id)
        done.last = f"waiting for room {run.run_id}: {why}"
        return True

    def _reap(self, done: Cycle) -> None:
        """Take what the steps that ended left: a run's record, or the error that ended it."""
        for found in self.slots.reap():
            self._ended(found, done)

    def _ended(self, found: Finished, done: Cycle) -> None:
        run = found.run
        done.stale.add(run.run_id)
        try:
            if found.error is not None:
                raise found.error
            if found.record is not None:
                done.progress |= self._carried(found.record, found.before, done)
            self.damage.cleared(run.run_id)
        except RunBusyError:
            done.last = f"skipped {run.run_id}, held by another controller"
        except Exception as error:
            self._failed(run, error, False, done)

    def settle(self, done: Cycle) -> None:
        """After a `once` cycle: wait for the steps started, and give the runs that had to wait for
        room their turn, as often as that takes."""
        while True:
            self.drain(done)
            if not done.crowded:
                return
            again = self.cycle(done.crowded)
            if not again.progress:
                return
            done.crowded = again.crowded

    def drain(self, done: Cycle) -> None:
        """Wait until no step runs, taking what each leaves."""
        self.beacon.between(self.cycles, self.last)
        while True:
            self._reap(done)
            if not len(self.slots) and not self.slots.wait(0):
                return
            self.slots.wait(POLL_SECONDS)

    def wait(self, pause: float, sleep: Callable[[float], None]) -> None:
        """Rest for `pause` seconds, or while steps run until one ends or the loop must stop."""
        if not len(self.slots):
            sleep(pause)
            return
        until = self.monotonic() + pause
        while not self.stop() and (left := until - self.monotonic()) > 0:
            if self.slots.wait(min(left, POLL_SECONDS)):
                return

    def _parked_visit(self, run: RunRecord, now: datetime, done: Cycle) -> None:
        """A parked damaged run is skipped, except that the owner's cancel is applied. A pause or
        a resume waits: either moves the run's record, which ends the park and sends the run
        back to the step that fails, and a pause adds nothing for a run nobody works."""
        done.parked.add(run.run_id)
        view = self.owner.view(RunView(run.state), run)
        if view.wanted is not Wanted.CANCELLED:
            return
        if choose(view, self.state.cutover_at, now).step is not Step.CONTROL:
            return
        done.stale.add(run.run_id)
        try:
            done.progress |= self._settle(run, view)
        except RunBusyError:
            return
        except Exception as error:
            kind = damage_kind(error)
            if kind is not None:
                self.damage.seen(run.run_id, run.version, kind, now, cancellable(error))
            done.progress |= self._broke(run, error, True)
            self._wake_for_backoff(run, True, done)

    def _handled(self, run: RunRecord, error: Exception) -> bool:
        """Whether the caller's `on_step_error` took the step's error, so the run is not backed off."""
        if self.on_step_error is None:
            return False
        try:
            return self.on_step_error(run.run_id, error)
        except Exception as hook:
            self.say(f"loop: the step error hook failed ({type(hook).__name__})")
            return False

    def _wake_for_backoff(self, run: RunRecord, controlling: bool, done: Cycle) -> None:
        """Add the end of the backoff a failed step just set to the cycle's wakes."""
        try:
            step = self.state.step(control_key(run.run_id) if controlling else run.run_id)
        except Exception:
            return
        if step is not None and step.not_before is not None:
            done.wakes.append(step.not_before)

    def _held(self, run: RunRecord, now: datetime, done: Cycle) -> datetime | None:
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

    def due(self, done: Cycle) -> Due | None:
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
        if done.live - done.views.keys() - done.parked:
            return Due(True, None, Why.WORK)
        judged = self.judged(done)
        return next_work(judged.views.values(), self.state.cutover_at, judged.now, judged.month)

    def judged(self, done: Cycle) -> Judged:
        """The views `due` hands to `next_work`, by run, with the time and the month they are judged at."""
        now = self.clock()
        self.owner.holding()
        month = month_of(self.owner.store, now) if self.before_carry is not None else NOT_HELD
        views: dict[str, RunView] = {}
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
            views[run_id] = view
        return Judged(now, month, views)

    def _step(self, step: Step, run: RunRecord, done: Cycle) -> bool:
        if step is Step.CONTROL:
            return self._settle(run, done.views[run.run_id][1])
        if step is Step.CARRY:
            return self._carry(run, done)
        if step is Step.REQUEST:
            return self._request(run)
        return self._publish(run, done)

    def _settle(self, run: RunRecord, view: RunView) -> bool:
        """Apply the owner's request. A cancel of a publishing run that has a request first
        records what GitHub holds for the run, once, so the owner hears of a pull request the
        cancel leaves behind; nothing there holds the cancel back."""
        cancelling = view.wanted is Wanted.CANCELLED
        request = self.viewer.current_request(run)
        if (
            cancelling
            and run.state is RunState.PUBLISHING
            and request is not None
            and not opened_late(request)
            and run.run_id not in self._looked
        ):
            self._looked.add(run.run_id)
            self._record_pull(run, request)
        moved = self.owner.settle(run)
        if cancelling and moved:
            self.publisher.forget(run.run_id)
        return moved

    def _record_pull(self, run: RunRecord, request: PublishRequest) -> None:
        what = "the owner asked to cancel the run"
        try:
            if self.backend.records.candidate(run.run_id) is None:
                return
            found = self.publisher.open_pull(run)
        except Exception as error:
            self.say(f"loop: no look for a pull request of {run.run_id} ({type(error).__name__})")
            problem = unchecked_problem(branch_name(run.run_id))
        else:
            if found is None:
                return
            problem = late_problem(found.url, what, found.state is PullState.MERGED)
        try:
            self.backend.records.fail_publish(request, problem, self.clock())
        except Exception as error:
            self.say(
                f"loop: a pull request of {run.run_id} was not recorded ({type(error).__name__})"
            )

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

    def _carry(self, run: RunRecord, done: Cycle) -> bool:
        """Start the run's attempt in a slot; the loop takes its result when it ends. With one
        slot at most the loop carries the run itself, as it always did."""
        before = self._mark(run.run_id)
        if self.serial:
            return self._carried(self._carry_now(run), before, done)
        self.slots.start(run, self.costs.of(run), before, lambda: self._carry_now(run))
        return True

    def _carry_now(self, run: RunRecord) -> RunRecord:
        return carry(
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
            dependencies=self.dependencies,
            bundles=self.backend.bundles,
            notes=self.backend.notes,
        )

    def _carried(self, record: RunRecord, before: object, done: Cycle) -> bool:
        self.state.step_ok(record.run_id)
        moved = self._mark(record.run_id) != before
        self.idle.pop(record.run_id, None)
        if not moved and record.state is RunState.RUNNING:
            self._rest(record, done)
        return moved

    def _rest(self, run: RunRecord, done: Cycle) -> None:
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

    def _publish(self, run: RunRecord, done: Cycle) -> bool:
        request = self.viewer.current_request(run)
        if request is None:
            return False
        outcome = self.publisher.publish(run, request)
        self.state.step_ok(run.run_id)
        if isinstance(outcome, Done):
            self.state.publish_ok(run.run_id)
            return True
        now = self.clock()
        if isinstance(outcome, Late):
            self._tell(run, outcome.problem, 1, now)
            return True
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
            noticed = error.notice if isinstance(error, RetryError) else ""
            what = (
                CONTROL_REASON
                if controlling
                else noticed or f"{STEP_REASON} ({type(error).__name__})"
            )
            text = f": {error}" if isinstance(error, ControllerError) else ""
            self.say(f"loop: run {run.run_id} failed {failures.count} times; {what}{text}")
            if notice_due(failures.count, 0):
                self._tell(run, what, failures.count, now)
        except Exception as handling:
            self.say(f"loop: run {run.run_id} could not be backed off ({type(handling).__name__})")
        return False

    def _tell(self, run: RunRecord, reason: str, count: int, at: datetime) -> None:
        self._tell_id(run.run_id, reason, count, at)

    def _tell_id(self, run_id: str, reason: str, count: int, at: datetime) -> bool:
        """Hand the notice on; False when the notifier refused it."""
        try:
            self.notifier.notify(Notice(run_id, "", reason, count, at))
        except Exception as error:
            self.say(f"loop: the notice for {run_id} was not delivered ({type(error).__name__})")
            return False
        return True

    def rest(self, pause: float) -> None:
        """After a cycle: say the loop sleeps for `pause`, or if it does not, that it is between steps."""
        if pause > 0:
            self.beacon.idle(self.cycles, self.last, pause)
        else:
            self.beacon.between(self.cycles, self.last)

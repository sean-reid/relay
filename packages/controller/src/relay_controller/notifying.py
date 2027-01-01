"""The loop's side of telling the owner's phone: find what is due, then send it once a cycle.

With no channel every method returns at once and nothing is read or written. While the store is
paused nothing is looked for; what is still true when it resumes is announced then.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from datetime import datetime
from functools import partial

from relay_controller import detecting
from relay_controller.channels import Channel
from relay_controller.damage import Damage
from relay_controller.held import month_hold_began, read_store
from relay_controller.loop_state import LoopState
from relay_controller.loop_steps import Step, choose
from relay_controller.loop_view import Viewer, reached_publishing
from relay_controller.messages import Key, Message
from relay_controller.notices import Notifier
from relay_controller.sending import STORE_SECONDS, Sender
from relay_controller.stopped import owner_stopped
from relay_domain.manifest import publishes_automatically
from relay_domain.publishing import PublishRequest, awaits_owner
from relay_domain.questions import drops
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, is_terminal
from relay_store.backend import Backend
from relay_store.budget import request_budget


class Telling:
    def __init__(
        self,
        backend: Backend,
        channel: Channel | None,
        state: LoopState,
        notifier: Notifier,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
        paused: Callable[[], bool],
        viewer: Viewer,
        damage: Damage,
        disk_short_since: Callable[[], datetime | None],
    ) -> None:
        self._backend = backend
        self._state = state
        self._clock = clock
        self._say = say
        self._paused = paused
        self._viewer = viewer
        self._damage = damage
        self._disk_short_since = disk_short_since
        self._sender = (
            None if channel is None else Sender(backend.outbox, channel, notifier, clock, say)
        )
        self._cutover: datetime | None = None
        self._said: set[str] = set()
        self._due: dict[str, Message] = {}
        self._reached: dict[tuple[str, int], datetime | None] = {}
        self._stops: dict[tuple[str, int], bool] = {}
        self._requests: dict[tuple[str, int], PublishRequest | None] = {}
        self._limits: dict[str, tuple[bool, int]] = {}
        self._waits: dict[str, bool] = {}
        self._damaged: dict[str, Sequence[Message]] = {}
        self._projects: dict[str, str | None] = {}

    def begin(self) -> None:
        """Start a cycle. The first start against a store stores the cutover; a later one reads it."""
        self._due = {}
        if self._sender is None or self._cutover is not None:
            return
        try:
            with request_budget(STORE_SECONDS):
                self._cutover = self._backend.outbox.set_cutover(self._clock())
        except Exception as error:
            self._say_once(
                "cutover",
                f"loop: the notification cutover could not be stored ({type(error).__name__})",
            )

    def listed(self, runs: Iterable[RunRecord], damaged: Iterable[str]) -> None:
        """Find what the listing alone shows: runs that ended, and runs whose record is damaged."""
        if not self._looking():
            return
        for run in runs:
            if is_terminal(run.state):
                self._ended(run)
        gone = set(damaged)
        self._damaged = {run_id: held for run_id, held in self._damaged.items() if run_id in gone}
        for run_id in sorted(gone):
            self._add("damaged", run_id, partial(self._damage_message, run_id))
        self._add("parked", "store", self._parked)

    def visited(self, run_id: str) -> None:
        """Find what is due for a run after the loop's step on it."""
        if not self._looking():
            return
        try:
            run = self._backend.records.run(run_id)
        except Exception as error:
            self._say(f"loop: a run could not be read for notifying ({type(error).__name__})")
            return
        if run.state is RunState.PAUSED:
            return
        cutover = self._at()
        project = run.project_id
        self._add(
            "run",
            run_id,
            lambda: detecting.ended(run, project, cutover, partial(self._stopped, run)),
        )
        if run.state is RunState.NEEDS_INPUT:
            self._add("question", run_id, lambda: self._questions(run, cutover))
        if run.state is RunState.PUBLISHING:
            self._add("publishing", run_id, lambda: self._publishing(run, cutover))
        self._add("defaulted", run_id, lambda: self._defaulted(run, cutover))
        if not is_terminal(run.state):
            self._add("task", run_id, lambda: self._tasks(run, cutover))
            self._add("step", run_id, lambda: self._steps(run, cutover))

    def send(self) -> None:
        """Send what this cycle found, and the month's and the disk's holds as they stand now.

        The holds are read here because the worker sets them during a visit, after the listing.
        """
        if self._looking():
            self._add("month", "store", self._month)
            self._add("disk", "store", self._disk)
        if self._sender is not None and self._cutover is not None:
            self._sender.send(list(self._due.values()))

    @property
    def dropped(self) -> int:
        """How many notices the sender stopped trying in this process, for any reason."""
        if self._sender is None:
            return 0
        return self._sender.abandoned(list(self._due.values()))

    def settled(self) -> bool:
        """Whether this cycle's notices need nothing more: with no channel there are none, else
        the cutover is stored and the sender holds nothing a later cycle would send."""
        if self._sender is None:
            return True
        return self._cutover is not None and self._sender.settled(list(self._due.values()))

    def _ended(self, run: RunRecord) -> None:
        if run.state not in detecting.FINISHED and run.updated_at >= self._at():
            self._add("late", run.run_id, partial(self._late, run))
        self._add(
            "run",
            run.run_id,
            partial(detecting.ended, run, run.project_id, self._at(), partial(self._stopped, run)),
        )

    def _late(self, run: RunRecord) -> Iterable[Message]:
        """A pull request left open on a run that ended. The request is read once for each
        version of a run, so a run that ended is not read again on every cycle."""
        key = (run.run_id, run.version)
        if key not in self._requests:
            self._requests[key] = self._backend.records.publish_request(run.run_id)
        return detecting.publish_late(run, run.project_id, self._requests[key], self._at())

    def _stopped(self, run: RunRecord) -> bool:
        """Whether the owner's stops alone ended the run. Read once for each version of a run,
        so a run that ended is not read again on every cycle."""
        key = (run.run_id, run.version)
        if key not in self._stops:
            self._stops[key] = owner_stopped(self._backend.records, run)
        return self._stops[key]

    def _month(self) -> Iterable[Message]:
        control = read_store(self._backend.control)
        began = None if control is None else month_hold_began(control)
        return detecting.month_limit(began, self._at())

    def _disk(self) -> Iterable[Message]:
        return detecting.disk_short(self._disk_short_since(), self._at())

    def _looking(self) -> bool:
        return self._sender is not None and self._cutover is not None and not self._paused()

    def _at(self) -> datetime:
        assert self._cutover is not None
        return self._cutover

    def _say_once(self, key: str, line: str) -> None:
        if key not in self._said:
            self._said.add(key)
            self._say(line)

    def _add(self, what: str, who: str, find: Callable[[], Iterable[Message]]) -> None:
        try:
            found = find()
            for message in found:
                self._due.setdefault(Key(message.key), message)
            if getattr(found, "skipped", 0):
                self._say_once(
                    f"{what}/{who}",
                    f"loop: a {what} message was skipped because a value is not an id",
                )
        except Exception as error:
            self._say_once(
                f"{what}/{who}/{type(error).__name__}",
                f"loop: {what} messages could not be looked for ({type(error).__name__})",
            )

    def _questions(self, run: RunRecord, cutover: datetime) -> Iterable[Message]:
        held = self._backend.records.questions(run.run_id)
        stopped = {q.task_id for q in held if drops(q)}
        pending = [q for q in held if q.pending and q.task_id not in stopped]
        return detecting.questions(run, run.project_id, pending, cutover)

    def _defaulted(self, run: RunRecord, cutover: datetime) -> Iterable[Message]:
        if not self._defaults(run):
            return []
        held = self._backend.records.questions(run.run_id)
        return detecting.defaulted(run, run.project_id, held, cutover)

    def _defaults(self, run: RunRecord) -> bool:
        """Whether the run's questions may take a default answer."""
        if run.input_revision not in self._waits:
            manifest = self._backend.inputs.manifest(run.input_revision)
            self._waits[run.input_revision] = manifest.execution.answer_default_hours is not None
        return self._waits[run.input_revision]

    def _request(self, run: RunRecord) -> PublishRequest | None:
        request = self._backend.records.publish_request(run.run_id)
        return request if request is not None and request.run_version == run.version else None

    def _publishing(self, run: RunRecord, cutover: datetime) -> Iterable[Message]:
        request = self._request(run)
        now = self._clock()
        view = replace(self._viewer.view(run, now, None), step_not_before=None)
        loop_files = choose(view, self._state.cutover_at, now).step is Step.REQUEST
        key = (run.run_id, run.version)
        if key not in self._reached:
            self._reached[key] = reached_publishing(self._backend.records, run.run_id)
        held = self._state.publish(run.run_id)
        stuck = held.request_at if held is not None and held.stuck else None
        # The request is recorded before the state file, and a loop can stop between the two.
        if request is not None and awaits_owner(request.problem):
            stuck = request.requested_at
        return [
            *detecting.ready_to_publish(
                run,
                run.project_id,
                request,
                loop_files,
                self._reached[key],
                cutover,
            ),
            *detecting.publish_stuck(run, run.project_id, request, stuck, cutover),
        ]

    def _tasks(self, run: RunRecord, cutover: datetime) -> Iterable[Message]:
        tasks = self._backend.records.tasks(run.run_id)
        if not any(task.infrastructure_retries for task in tasks):
            return []
        _, limit = self._manifest(run)
        return detecting.task_infrastructure(run, run.project_id, tasks, limit, cutover)

    def _steps(self, run: RunRecord, cutover: datetime) -> Iterable[Message]:
        failing = self._state.step(run.run_id)
        if failing is None:
            return []
        return detecting.steps_failing(
            run, run.project_id, failing.count, failing.not_before, cutover
        )

    def _manifest(self, run: RunRecord) -> tuple[bool, int]:
        """Whether the run publishes automatically, and its infrastructure retry limit."""
        if run.input_revision not in self._limits:
            manifest = self._backend.inputs.manifest(run.input_revision)
            self._limits[run.input_revision] = (
                publishes_automatically(manifest.policy.publication),
                manifest.execution.max_infrastructure_retries,
            )
        return self._limits[run.input_revision]

    def _parked(self) -> Iterable[Message]:
        """What the owner is told of each run parked as damaged: one message per run and version."""
        for run_id, held in self._damage.ripe().items():
            yield from detecting.parked(
                run_id,
                held.kind.value,
                held.version,
                held.last,
                held.cancel,
                self._project(run_id),
            )

    def _project(self, run_id: str) -> str | None:
        """The project of a parked run: from its record, else from the manifest its last audit
        event names, else None. Read once, since a parked run stays unreadable."""
        if run_id not in self._projects:
            try:
                project = self._backend.records.run(run_id).project_id
            except Exception:
                try:
                    events = self._backend.records.events(run_id)
                    last = max(events, key=lambda event: event.at)
                    project = self._backend.inputs.manifest(last.input_revision).project_id
                except Exception:
                    project = None
            self._projects[run_id] = project
        return self._projects[run_id]

    def _damage_message(self, run_id: str) -> Sequence[Message]:
        """The message for a run whose record is damaged, from its last audit event."""
        if run_id not in self._damaged:
            events = self._backend.records.events(run_id)
            if not events:
                return []
            last = max(events, key=lambda event: event.at)
            project = self._backend.inputs.manifest(last.input_revision).project_id
            self._damaged[run_id] = detecting.damaged(run_id, project, last.at, self._at())
        return self._damaged[run_id]

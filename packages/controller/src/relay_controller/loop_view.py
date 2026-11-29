"""Reading a run's records into the view the loop's choice works from."""

from datetime import datetime

from relay_controller.enduring import FIRST_BACKOFF
from relay_controller.loop_state import LoopState
from relay_controller.loop_steps import Asked, RunView
from relay_controller.questions import heal, workability
from relay_domain.events import EntityKind
from relay_domain.manifest import publishes_automatically
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_publish.publish import WORKSPACE_REPOSITORY
from relay_store.backend import Backend
from relay_store.records import Records


class Viewer:
    """Builds `RunView`s, remembering what a run's records cannot change."""

    def __init__(self, backend: Backend, state: LoopState) -> None:
        self._backend = backend
        self._state = state
        self._automatic: dict[str, bool] = {}
        self._reached: dict[tuple[str, int], datetime | None] = {}

    def view(self, run: RunRecord, now: datetime, idle_until: datetime | None) -> RunView:
        step = self._state.step(run.run_id)
        wait = None if step is None else step.not_before
        if run.state is RunState.NEEDS_INPUT:
            records = self._backend.records
            heal(records, run, now)
            workable = workability(records, run).workable
            return RunView(run.state, workable=workable, step_not_before=wait)
        if run.state is not RunState.PUBLISHING:
            return RunView(run.state, step_not_before=wait, idle_until=idle_until)
        request = self.current_request(run)
        asked = Asked.NO if request is None else Asked.PENDING if request.pending else Asked.FAILED
        held = (self._backend.scratch.workspace(run.run_id) / WORKSPACE_REPOSITORY).is_dir()
        automatic = request is None and self._publishes_automatically(run)
        return RunView(
            run.state,
            asked=asked,
            automatic=automatic,
            reached_publishing=self._reached_publishing(run) if automatic else None,
            held_here=held,
            step_not_before=wait,
            publish_not_before=self._publish_not_before(run, request),
        )

    def current_request(self, run: RunRecord) -> PublishRequest | None:
        """The run's request when it was made at the run's current version."""
        request = self._backend.records.publish_request(run.run_id)
        return request if request is not None and request.run_version == run.version else None

    def _publish_not_before(
        self, run: RunRecord, request: PublishRequest | None
    ) -> datetime | None:
        if request is None:
            return None
        held = self._state.publish(run.run_id)
        if held is not None and held.request_at == request.requested_at:
            return held.not_before
        if request.attempted_at is not None:
            return request.attempted_at + FIRST_BACKOFF
        return None

    def _publishes_automatically(self, run: RunRecord) -> bool:
        if run.input_revision not in self._automatic:
            manifest = self._backend.inputs.manifest(run.input_revision)
            self._automatic[run.input_revision] = publishes_automatically(
                manifest.policy.publication
            )
        return self._automatic[run.input_revision]

    def _reached_publishing(self, run: RunRecord) -> datetime | None:
        """When the run's latest move to publishing happened, from its audit events.

        Events are written once and never change; the run record's updated_at moves with any
        later write.
        """
        key = (run.run_id, run.version)
        if key not in self._reached:
            self._reached[key] = reached_publishing(self._backend.records, run.run_id)
        return self._reached[key]


def reached_publishing(records: Records, run_id: str) -> datetime | None:
    moves = [
        event.at
        for event in records.events(run_id)
        if event.entity is EntityKind.RUN and event.new_state == RunState.PUBLISHING.value
    ]
    return max(moves, default=None)

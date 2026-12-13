"""What the worker machine does to DynamoDB and S3, run for real against local servers.

The owner's side (submitting, answering, pausing, cancelling) goes through the same stores with
the recorder off. The worker's side is `work_loop` itself, scripted, with the loop lock, outbox,
lifecycle record, evidence and month hold in play.
"""

import signal
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aws_recorder import Recorder, Touch
from recording_channel import RecordingChannel
from scripted import ScriptedSandbox
from slice_support import GOOD, OWNER, init_repo, submit_slice_to

import s3_server
from relay_cli.carry import CarryFrom
from relay_controller.channels import ChannelError
from relay_controller.checks import LOCAL
from relay_controller.environments import Sandboxes
from relay_controller.orphans import Swept
from relay_controller.scripted import Script
from relay_domain.control import Wanted
from relay_domain.lifecycle import Beat, HostUpdate, Parked, Sleep, Why
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState
from relay_store import backend as selection
from relay_store.answering import record
from relay_store.backend import Backend, open_backend
from relay_worker import loop_main
from relay_worker.models import Evidence
from relay_worker.scripted_attempts import SCRIPTED

ASKED = AskedQuestion(
    kind=QuestionKind.CONFLICT, text="Which wording wins?", choices=("The check", "The brief")
)
FIRST = GOOD.tasks["api"][0]
ASKING = Script(
    tasks={
        **GOOD.tasks,
        "api": (
            FIRST.model_copy(update={"status": ResultStatus.BLOCKED, "questions": (ASKED,)}),
            FIRST,
        ),
    }
)
TALLY = Decimal("0.05")
ROOMY = Decimal("50.00")
SPENT_NANOS = 60_000_000


def cloud_with_recorder(
    cloud_settings: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> tuple[Backend, Recorder]:
    buckets = {
        cloud_settings[selection.BUCKET]: "inputs",
        cloud_settings[selection.EVIDENCE_BUCKET]: "evidence",
    }
    recorder = Recorder(buckets)
    for name in ("dynamodb_client", "s3_client", "s3_evidence_client"):
        made = getattr(selection, name)

        def wrapped(*args: Any, made: Callable[..., Any] = made, **kwargs: Any) -> Any:
            return recorder.attach(made(*args, **kwargs))

        monkeypatch.setattr(selection, name, wrapped)
    return open_backend(None, cloud_settings), recorder


def _submit(backend: Backend, repo: Any, name: str, carry_from: CarryFrom | None = None) -> str:
    def only_first(run: dict[str, Any]) -> None:
        run["project_id"] = f"role-{name}"
        run["tasks"] = run["tasks"][:1]
        run["execution"]["max_semantic_attempts_per_task"] = 2

    def only_its_check(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:1]

    return submit_slice_to(
        repo,
        backend.records,
        backend.inputs,
        only_first,
        only_its_check,
        datetime.now(UTC),
        carry_from=carry_from,
    )


class Scenario:
    def __init__(self, backend: Backend, recorder: Recorder) -> None:
        self.backend = backend
        self.recorder = recorder
        self.said: list[str] = []
        self.channel = RecordingChannel([ChannelError("the service is down")])
        self.sandbox = ScriptedSandbox(lambda tree, out: 0)

    @contextmanager
    def owner(self) -> Iterator[None]:
        """The owner or the API acting: not the worker, so not recorded."""
        was, self.recorder.active = self.recorder.active, False
        try:
            yield
        finally:
            self.recorder.active = was

    def states(self, *run_ids: str) -> list[RunState]:
        with self.owner():
            return [self.backend.records.run(run_id).state for run_id in run_ids]

    def loop(self, script: Script, limit: Decimal, **options: Any) -> int:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(loop_main, "available", lambda: True)
            patch.setattr(loop_main, "sweep", lambda *a, **k: Swept(0, 0, 0))
            return loop_main.work_loop(
                self.backend,
                month_limit_usd=limit,
                script=script,
                sandboxes=Sandboxes(self.sandbox),
                runner=LOCAL,
                warn=self.said.append,
                channel=self.channel,
                interval=0.01,
                **options,
            )

    def answer_pending(self) -> None:
        with self.owner():
            for question in self.backend.records.pending_questions().questions:
                record(
                    self.backend.records,
                    self.backend.evidence,
                    question,
                    "The check",
                    OWNER,
                    datetime.now(UTC),
                )

    def seed_spend(self, month: str) -> None:
        with self.owner():
            earlier = Evidence(
                run_id="00000000-aaaa-4bbb-8ccc-eeeeeeeeeeee",
                task_id="api",
                attempt_id="api-1",
                number=1,
                model="claude-sonnet-5-5",
                effort="medium",
                max_output_tokens=1,
                max_turns=1,
                outcome="candidate",
                month=month,
                ledger_nanos=SPENT_NANOS,
            )
            self.backend.evidence.write(
                earlier.run_id, "api", "api-1", earlier.model_dump_json().encode()
            )

    def lifecycle(self, parked: str) -> None:
        now = datetime.now(UTC)
        life = self.backend.lifecycle
        life.woke(now)
        life.beat(Beat(at=now, host="host-1", started_at=now, cycle=1, boot="boot-1"))
        life.sleep(
            Sleep(
                slept_at=now,
                wake_at=now + timedelta(hours=1),
                cutover_at=now,
                parked=(Parked(run_id=parked, version=0, why=Why.HOLD),),
                release="1.2.3",
                limit_usd="50.00",
                status=0,
                host_update=HostUpdate.OK,
            ),
            now,
        )


def _vanish_when_tallied(recorder: Recorder, settings: dict[str, str], run_id: str) -> list[str]:
    """Delete the run's evidence between the tally's listing and its reads, as a lifecycle rule
    or another process could, so the real read fails on the real server."""
    client = s3_server.client_for(settings[selection.S3_ENDPOINT])
    bucket = settings[selection.EVIDENCE_BUCKET]
    deleted: list[str] = []

    def hook(prefix: str, page: dict[str, Any]) -> None:
        frame = sys._getframe()
        names = set()
        while frame is not None:
            names.add(frame.f_code.co_name)
            frame = frame.f_back  # type: ignore[assignment]
        if prefix == f"runs/{run_id}/evidence/" and "rebuild" in names:
            for item in page.get("Contents", []):
                client.delete_object(Bucket=bucket, Key=item["Key"])
                deleted.append(item["Key"])

    recorder.after_listing = hook
    return deleted


def _leave_evidence(backend: Backend, run_id: str, month: str) -> None:
    left = Evidence(
        run_id=run_id,
        task_id="api",
        attempt_id="api-0",
        number=0,
        model=SCRIPTED,
        effort=SCRIPTED,
        max_output_tokens=0,
        max_turns=0,
        outcome="candidate",
        month=month,
    )
    backend.evidence.write(run_id, "api", "api-0", left.model_dump_json().encode())


def run(
    backend: Backend, recorder: Recorder, settings: dict[str, str], tmp_path: Path
) -> list[Touch]:
    scenario = Scenario(backend, recorder)
    repo = init_repo(tmp_path / "project")
    asks, paused, cancelled = (_submit(backend, repo, n) for n in ("asks", "paused", "cancelled"))
    with scenario.owner():
        decide = backend.control.request
        decide(paused, Wanted.PAUSED, OWNER, datetime.now(UTC))
        decide(cancelled, Wanted.CANCELLED, OWNER, datetime.now(UTC))
    recorder.active = True
    turns: list[int] = []

    def between_cycles(seconds: float) -> None:
        turns.append(1)
        scenario.answer_pending()
        if scenario.states(paused) == [RunState.PAUSED]:
            with scenario.owner():
                backend.control.request(paused, Wanted.RUNNING, OWNER, datetime.now(UTC))
        done = scenario.states(asks, paused, cancelled)
        if done == [RunState.PUBLISHING, RunState.PUBLISHING, RunState.CANCELLED]:
            signal.raise_signal(signal.SIGINT)
        assert len(turns) < 60, done

    assert scenario.loop(ASKING, ROOMY, sleep=between_cycles) == 0
    assert scenario.states(asks, paused, cancelled) == [
        RunState.PUBLISHING,
        RunState.PUBLISHING,
        RunState.CANCELLED,
    ]
    scenario.lifecycle(cancelled)
    assert backend.evidence.read_one(asks, "api", "api-99") is None

    month = datetime.now(UTC).strftime("%Y-%m")
    scenario.seed_spend(month)
    with scenario.owner():
        held = _submit(backend, repo, "held")
    assert scenario.loop(GOOD, TALLY, once=True) == 0
    assert scenario.states(held) == [RunState.QUEUED]
    with scenario.owner():
        assert backend.control.store_control().paused
    with scenario.owner():
        unreadable = _submit(backend, repo, "unreadable")
        _leave_evidence(backend, unreadable, month)
        carrying = _submit(backend, repo, "carrying", CarryFrom(asks, backend))
    vanished = _vanish_when_tallied(recorder, settings, unreadable)
    assert scenario.loop(GOOD, ROOMY, once=True) == 0
    assert scenario.states(held, unreadable, carrying) == [RunState.PUBLISHING] * 3
    with scenario.owner():
        (taken,) = backend.records.tasks(carrying)
    assert taken.carried is not None
    assert vanished
    recorder.active = False
    assert scenario.channel.sent
    return recorder.touches

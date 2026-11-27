"""Runs in the real stores.

Every run is a bundle prepared and submitted with the CLI's own `prepare` and `submit`. Three
reach their state through the real carry path with the scripted worker: the one waiting on the
owner (a blocked task), the one ready to publish, and the one that goes on to its pull request
after that. The rest are reached by advancing records directly with `Records.advance`, which is
what the controller's moves write but with no controller running: running, failed, cancelled,
the move to a pull request (with the URL as event evidence), merged, and the long histories.
Attempt evidence is written directly to the evidence store as JSON, not by a worker.
"""

import json
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from slice_support import GOOD, SLICE, init_repo, scripted

from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_domain.events import Actor, ActorKind
from relay_domain.results import ResultStatus
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.dynamo import create_table
from repo_fixture import isolated_git

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="controller-1")
PULL_REQUEST = "https://github.com/sean-reid/relay-demo/pull/12"
NEXT_MOVE = {
    RunState.QUEUED: RunState.RUNNING,
    RunState.RUNNING: RunState.PAUSED,
    RunState.PAUSED: RunState.QUEUED,
}
FINISHING = (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING, RunState.MERGED)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)

BLOCKED: Script = Script(
    tasks={
        **GOOD.tasks,
        "api": (
            Step(
                status=ResultStatus.BLOCKED,
                summary="the brief and the protected tests disagree",
                uncertainties=("which of the two should hold",),
            ),
        ),
    }
)


class Seeder:
    """Builds runs in `backend`, one checkout and one clock behind all of them."""

    def __init__(self, backend: Backend, table: str, dynamodb: Any) -> None:
        self.backend = backend
        self.table = table
        self.dynamodb = dynamodb
        self.home = Path(tempfile.mkdtemp(prefix="relay-dashboard-"))
        with self._git():
            self.repo = init_repo(self.home / "project")
        self.long_run: str | None = None

    def close(self) -> None:
        shutil.rmtree(self.home, ignore_errors=True)

    @contextmanager
    def _git(self) -> Iterator[None]:
        with isolated_git(self.home / "git"):
            yield

    def reset(self) -> None:
        """Empty the table. Inputs and evidence are keyed by content and by run, so they stay."""
        self.dynamodb.delete_table(TableName=self.table)
        self.dynamodb.get_waiter("table_not_exists").wait(TableName=self.table)
        create_table(self.dynamodb, self.table)
        self.long_run = None

    def submit(self, project: str, at: datetime) -> RunRecord:
        """Prepare the local-slice handoff from the checkout under `project` and submit it."""
        directory = self.repo.root / ".relay" / "handoffs" / "slice"
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        manifest = yaml.safe_load((SLICE / "run.yaml").read_text())
        manifest["project_id"] = project
        (directory / "run.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
        (directory / "acceptance.json").write_text((SLICE / "acceptance.json").read_text())
        (directory / "brief.md").write_text("# Goal\n\nDescribe reach in three places.\n")
        (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
        decision = {"id": "wording", "summary": "Call it reach.", "status": "decided"}
        (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
        with self._git():
            prepared = prepare(directory, self.repo.root)
            if not prepared.ready:
                raise RuntimeError(f"the handoff is not ready: {prepared.problems}")
            key = f"seed-{uuid.uuid4().hex}"
            queued = submit(directory, self.backend.records, self.backend.inputs, OWNER, at, key)
        shutil.rmtree(directory)
        return queued.run

    def move(self, run: RunRecord, *targets: RunState, at: datetime) -> RunRecord:
        """Advance the record one state at a time with `Records.advance`; no controller runs."""
        for number, target in enumerate(targets):
            run = self.backend.records.advance(
                run,
                target,
                actor=CONTROLLER,
                at=at + timedelta(seconds=number),
                rationale=f"the controller moved the run to {target.value.replace('_', ' ')}",
            )
        return run

    def carried(self, project: str, started: datetime, script: Script = GOOD) -> RunRecord:
        """Submit, then carry with the scripted worker, as `relay-controller run --script` does."""
        run = self.submit(project, started)
        ticks = iter(range(1, 100_000))

        def clock() -> datetime:
            return started + timedelta(seconds=next(ticks))

        with self._git():
            return carry(
                self.backend.records,
                self.backend.inputs,
                self.backend.scratch,
                run.run_id,
                scripted(script),
                clock,
            )

    def evidence(self, run_id: str, task: str, attempt: str, cost: str, model: str) -> None:
        """Write an attempt's evidence object directly, in the shape a worker leaves, so spend shows."""
        body = {
            "run_id": run_id,
            "task_id": task,
            "attempt_id": attempt,
            "model": model,
            "effort": "medium",
            "turns": 5,
            "requests": 3,
            "input_tokens": 40792,
            "output_tokens": 3058,
            "subject_replaced": False,
            "ledger_usd": cost,
        }
        self.backend.evidence.write(run_id, task, attempt, json.dumps(body).encode())

    def default(self) -> dict[str, str]:
        """One run in each of the states the Runs screen groups, newest first.

        Real prepare, submit and carry: question (a blocked task), publishing, and the run that
        becomes the pull request (carried to publishing first). Advanced directly: running,
        failed, cancelled, and the final move to completed_with_pr. Evidence is written directly.
        """
        now = datetime.now(UTC)
        ids: dict[str, str] = {}

        question = self.carried("durations-weeks", now - 14 * MINUTE, BLOCKED)
        ids["question"] = question.run_id
        assert question.state is RunState.NEEDS_INPUT, question.state

        publishing = self.carried("iso-durations", now - 6 * HOUR)
        self.evidence(publishing.run_id, "api", "api-1", "0.079200000", "sonnet")
        ids["publishing"] = publishing.run_id
        assert publishing.state is RunState.PUBLISHING, publishing.state

        running = self.move(
            self.submit("store-seam", now - 3 * MINUTE), RunState.RUNNING, at=now - 2 * MINUTE
        )
        ids["running"] = running.run_id

        landed = self.carried("iso-durations", now - 7 * HOUR)
        self.evidence(landed.run_id, "api", "api-1", "0.079200000", "sonnet")
        landed = self.backend.records.advance(
            landed,
            RunState.COMPLETED_WITH_PR,
            actor=CONTROLLER,
            at=now - 6 * HOUR - 30 * MINUTE,
            rationale="the pull request was opened",
            evidence=(PULL_REQUEST,),
        )
        ids["pullRequest"] = landed.run_id

        failed = self.move(
            self.submit("durations-parse", now - 26 * HOUR),
            RunState.RUNNING,
            RunState.FAILED,
            at=now - 25 * HOUR,
        )
        ids["failed"] = failed.run_id

        cancelled = self.move(
            self.submit("durations-second", now - 30 * HOUR), RunState.CANCELLED, at=now - 29 * HOUR
        )
        ids["cancelled"] = cancelled.run_id
        return ids

    def finished(self, count: int) -> list[str]:
        """`count` runs that merged: one real prepare and submit, the same stored bundle queued
        again under new keys, and every state after queued advanced directly."""
        if count < 1:
            return []
        now = datetime.now(UTC)
        first = self.submit("archive", now - 48 * HOUR)
        index = self.backend.inputs.index(first.input_revision)
        manifest = self.backend.inputs.manifest(first.input_revision)
        runs = [first]
        for number in range(1, count):
            key = f"archive-{uuid.uuid4().hex}"
            at = now - 48 * HOUR - number * MINUTE
            runs.append(self.backend.records.submit(index, manifest, key, OWNER, at).run)
        ids = []
        for number, run in enumerate(runs):
            at = now - 47 * HOUR - number * MINUTE
            ids.append(self.move(run, *FINISHING, at=at).run_id)
        return ids

    def add_finished(self, count: int) -> list[str]:
        return self.finished(count)

    def long(self, events: int) -> str:
        """A run with a long history: a real submit, then `events` moves written directly with
        `Records.advance`, each with a numbered reason."""
        run = self.submit("long-history", datetime.now(UTC) - MINUTE)
        self.long_run = run.run_id
        self.extend_long(events)
        return run.run_id

    def extend_long(self, events: int) -> None:
        if self.long_run is None:
            raise RuntimeError("there is no long run to extend")
        records = self.backend.records
        run = records.run(self.long_run)
        number = len(records.events(self.long_run))
        for _ in range(events):
            run = records.advance(
                run,
                NEXT_MOVE[run.state],
                actor=CONTROLLER,
                at=datetime.now(UTC),
                rationale=f"event {number}",
            )
            number += 1

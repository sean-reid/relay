"""Runs in the real stores.

Every run is a bundle prepared and submitted with the CLI's own `prepare` and `submit`. Three
reach their state through the real carry path with the scripted worker: the one waiting on the
owner (a blocked task), the one ready to publish, and the one that goes on to its pull request
after that. The rest are reached by advancing records directly with `Records.advance`, which is
what the controller's moves write but with no controller running: running, failed, cancelled,
the move to a pull request (with the URL as event evidence), merged, and the long histories.
Attempt evidence is written directly to the evidence store as JSON, not by a worker.

The questions scenarios are made by the same carry path: a scripted worker that ends its step
blocked with questions, and a worker that fails twice the same way so the controller asks its
own "Try again" or "Drop the task". `answer` stores an answer through the code the API and the
CLI share, and `work` carries a run again, as the controller does after an answer.
"""

import json
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from slice_support import GOOD, SLICE, init_repo, scripted

from records_fixture import damage
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_domain.events import Actor, ActorKind
from relay_domain.evidence import Evidence
from relay_domain.money import format_usd, to_nanos
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.answering import find, record
from relay_store.backend import Backend
from relay_store.dynamo import create_table
from relay_store.summary import refresh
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

RETRIED: Script = Script(
    tasks={
        **GOOD.tasks,
        "api": (
            Step(write={"src/api.txt": "nothing to see\n"}, summary="first try"),
            *GOOD.tasks["api"],
        ),
    }
)
WORKER_ASKS = Step(
    status=ResultStatus.BLOCKED,
    summary="the brief and the protected tests disagree",
    questions=(
        AskedQuestion(
            kind=QuestionKind.CONFLICT,
            text=(
                "The brief says a duration may mix weeks with other units, but two protected "
                "tests reject P1W2D. Which should hold?"
            ),
            choices=("Follow the tests", "Follow the brief", "Cancel this task"),
        ),
    ),
)
WORKER_ASKS_PLAIN = Step(
    status=ResultStatus.BLOCKED,
    summary="the spec does not say",
    questions=(
        AskedQuestion(
            kind=QuestionKind.SCOPE,
            text="Should the parser accept lower-case unit letters, such as p1w?",
        ),
    ),
)
LONG_PARAGRAPH = (
    "The configuration loader reads three files in turn and the second one overrides the first "
    f"where they disagree, but the brief says the first wins. {'A' * 120} Which order should "
    "hold when the files disagree on a value that has no default? "
)
LONG_TEXT = (LONG_PARAGRAPH * 10)[:3000]
WORKER_ASKS_LONG = Step(
    status=ResultStatus.BLOCKED,
    summary="the order of the files is unclear",
    questions=(AskedQuestion(kind=QuestionKind.OTHER, text=LONG_TEXT, choices=("First wins",)),),
)
WRONG = Step(write={"src/api.txt": "nothing useful\n"}, summary="plain wording")
STUCK: Script = Script(tasks={**GOOD.tasks, "api": (WRONG, WRONG, *GOOD.tasks["api"])})
MANY: Script = Script(
    tasks={
        **GOOD.tasks,
        "api": (
            Step(
                status=ResultStatus.BLOCKED,
                summary="ten things are unclear",
                questions=tuple(
                    AskedQuestion(kind=QuestionKind.OTHER, text=f"Question number {number}?")
                    for number in range(1, 11)
                ),
            ),
        ),
    }
)
PROVISIONAL = "the attempt did not finish; the most it could spend is counted as held"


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
        self.state_ids: dict[str, str] = {}
        self.scripts: dict[str, Script] = {}

    def close(self) -> None:
        shutil.rmtree(self.home, ignore_errors=True)

    @contextmanager
    def _git(self) -> Iterator[None]:
        with isolated_git(self.home / "git"):
            yield

    def reset(self) -> None:
        """Empty the table and the evidence. Inputs are keyed by content, so they stay."""
        self.dynamodb.delete_table(TableName=self.table)
        self.dynamodb.get_waiter("table_not_exists").wait(TableName=self.table)
        create_table(self.dynamodb, self.table)
        self.clear_evidence()
        self.long_run = None
        self.scripts.clear()

    def submit(self, project: str, at: datetime, attempts: int | None = None) -> RunRecord:
        """Prepare the local-slice handoff from the checkout under `project` and submit it."""
        directory = self.repo.root / ".relay" / "handoffs" / "slice"
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        manifest = yaml.safe_load((SLICE / "run.yaml").read_text())
        manifest["project_id"] = project
        if attempts is not None:
            manifest["execution"]["max_semantic_attempts_per_task"] = attempts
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

    def carried(
        self, project: str, started: datetime, script: Script = GOOD, attempts: int | None = None
    ) -> RunRecord:
        """Submit, then carry with the scripted worker, as `relay-controller run --script` does."""
        run = self.submit(project, started, attempts)
        self.scripts[run.run_id] = script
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
                evidence=self.backend.evidence,
            )

    def questions(self) -> dict[str, str]:
        """Four runs that wait on the owner, oldest question first: a worker's question with
        choices, a worker's question without, the controller's own after two identical failures,
        and a worker's question of 3000 characters. Every one is asked by a real carry."""
        now = datetime.now(UTC)
        made = {
            "choices": self.carried(
                "durations-weeks", now - 40 * MINUTE, self._asking(WORKER_ASKS)
            ),
            "plain": self.carried(
                "iso-durations", now - 30 * MINUTE, self._asking(WORKER_ASKS_PLAIN)
            ),
            "stuck": self.carried("durations-parse", now - 20 * MINUTE, STUCK, attempts=4),
            "long": self.carried(
                "config-loader", now - 10 * MINUTE, self._asking(WORKER_ASKS_LONG)
            ),
        }
        for name, run in made.items():
            assert run.state is RunState.NEEDS_INPUT, (name, run.state)
        return {name: run.run_id for name, run in made.items()}

    def many_questions(self) -> dict[str, str]:
        """One run whose worker asked ten questions at once, so the tab's badge reads 9+."""
        run = self.carried("many-questions", datetime.now(UTC) - 5 * MINUTE, MANY)
        assert run.state is RunState.NEEDS_INPUT, run.state
        return {"many": run.run_id}

    @staticmethod
    def _asking(step: Step) -> Script:
        return Script(tasks={**GOOD.tasks, "api": (step, *GOOD.tasks["api"])})

    def answer(self, run_id: str, question_id: str, text: str) -> None:
        """Answer a question as another client would, through the code the API and CLI share."""
        records = self.backend.records
        found = find(records, run_id, question_id)
        record(records, self.backend.evidence, found, text, OWNER, datetime.now(UTC))

    def damage(self, run_id: str, question_id: str) -> None:
        """Overwrite a stored question with text that does not load."""
        stored = [q for q in self.backend.records.questions(run_id) if q.question_id == question_id]
        damage(self.backend.records, stored[0], "{broken")

    def work(self, run_id: str) -> str:
        """Carry the run again with the script it was seeded with, as the controller does."""
        with self._git():
            moved = carry(
                self.backend.records,
                self.backend.inputs,
                self.backend.scratch,
                run_id,
                scripted(self.scripts[run_id]),
                evidence=self.backend.evidence,
            )
        self.summarise(run_id)
        return moved.state.value

    def evidence(
        self,
        run_id: str,
        task: str,
        attempt: str,
        cost: str,
        model: str,
        *,
        effort: str = "medium",
        held: str = "0",
        month: str | None = None,
        detail: str = "",
    ) -> None:
        """Write an attempt's evidence object the way a worker leaves it, so spend shows."""
        settled, holding = to_nanos(Decimal(cost)), to_nanos(Decimal(held))
        body = Evidence(
            run_id=run_id,
            task_id=task,
            attempt_id=attempt,
            number=int(attempt.rsplit("-", 1)[1]),
            model=model,
            effort=effort,
            max_output_tokens=4000,
            max_turns=20,
            outcome="candidate",
            month=month or datetime.now(UTC).strftime("%Y-%m"),
            detail=detail,
            turns=5,
            requests=3,
            input_tokens=40792,
            output_tokens=3058,
            ledger_nanos=settled,
            ledger_usd=format_usd(Decimal(settled).scaleb(-9)),
            held_nanos=holding,
            held_usd=format_usd(Decimal(holding).scaleb(-9)),
        )
        self.backend.evidence.write(run_id, task, attempt, body.model_dump_json().encode())
        if run_id in self.backend.records.summaries([run_id]):
            self.summarise(run_id)

    def summarise(self, run_id: str) -> None:
        """Rewrite the run's summary from its records, as the controller does after a move."""
        problem = refresh(self.backend.records, self.backend.evidence, run_id)
        if problem:
            raise RuntimeError(f"the summary of {run_id} was not saved: {problem}")

    def clear_evidence(self) -> None:
        """Remove every evidence object, so a scenario starts with the spend it seeds."""
        evidence = self.backend.evidence
        client, bucket = evidence.client, evidence.bucket  # type: ignore[attr-defined]
        pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket)
        keys = [{"Key": item["Key"]} for page in pages for item in page.get("Contents", [])]
        for start in range(0, len(keys), 500):
            client.delete_objects(Bucket=bucket, Delete={"Objects": keys[start : start + 500]})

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
        self.summarise(landed.run_id)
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
        self.state_ids = ids
        return ids

    def wide(self) -> str:
        """A run whose project name and blocker are long and unbroken, whose only failing task a real carry gave up on."""
        script = Script(
            tasks={
                **GOOD.tasks,
                "api": (Step(status=ResultStatus.FAILED, summary="x" * 300),) * 2,
            }
        )
        run = self.carried("a" * 60, datetime.now(UTC) - MINUTE, script)
        assert run.state is RunState.INCOMPLETE, run.state
        return run.run_id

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

    def spend(self) -> dict[str, str]:
        """Attempts with evidence across two models on top of the default runs: a run whose first
        attempt a real check rejected and that was retried (real carry), a provisional record that
        still holds funds on the running run, and a record from the previous month."""
        now = datetime.now(UTC)
        retried = self.carried("durations-retry", now - 40 * MINUTE, RETRIED)
        run_id = retried.run_id
        self.evidence(run_id, "api", "api-1", "0.0084", "haiku", effort="low")
        self.evidence(run_id, "api", "api-2", "0.0310", "sonnet")
        self.evidence(run_id, "cli", "cli-1", "0.0040", "haiku", effort="low")
        self.evidence(run_id, "guide", "guide-1", "0.0100", "sonnet")
        running = self.state_ids["running"]
        self.evidence(running, "api", "api-1", "0", "sonnet", held="0.50", detail=PROVISIONAL)
        last_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        landed = self.state_ids["pullRequest"]
        self.evidence(landed, "api", "api-9", "3.00", "sonnet", month=last_month)
        return {"retried": run_id}

    def damaged(self) -> None:
        """One evidence object that is not JSON, in the running run's directory."""
        self.backend.evidence.write(self.state_ids["running"], "api", "api-77", b"{broken")

    def bulk(self, count: int) -> list[str]:
        """`count` runs with one accepted attempt and its evidence each: the stored bundle queued
        again under new keys, the task and attempt records written and moved directly."""
        now = datetime.now(UTC)
        first = self.submit("bulk", now - 40 * HOUR)
        index = self.backend.inputs.index(first.input_revision)
        manifest = self.backend.inputs.manifest(first.input_revision)
        runs = [first]
        for number in range(1, count):
            key = f"bulk-{uuid.uuid4().hex}"
            at = now - 40 * HOUR - number * MINUTE
            runs.append(self.backend.records.submit(index, manifest, key, OWNER, at).run)
        records = self.backend.records
        for number, run in enumerate(runs):
            at = now - 39 * HOUR - number * MINUTE
            records.create(
                TaskRecord(
                    schema_version="1.0",
                    run_id=run.run_id,
                    task_id="api",
                    input_revision=run.input_revision,
                    state=TaskState.PENDING,
                    version=0,
                    updated_at=at,
                )
            )
            attempt = AttemptRecord(
                schema_version="1.0",
                run_id=run.run_id,
                task_id="api",
                attempt_id="api-1",
                number=1,
                input_revision=run.input_revision,
                state=AttemptState.CLAIMED,
                version=0,
                holder="controller-1",
                fencing_token=1,
                base_commit="1" * 40,
                updated_at=at,
            )
            records.create(attempt)
            steps = (AttemptState.RUNNING, AttemptState.SUBMITTED, AttemptState.ACCEPTED)
            for step, target in enumerate(steps):
                attempt = records.advance(
                    attempt,
                    target,
                    actor=CONTROLLER,
                    at=at + timedelta(seconds=step + 1),
                    rationale=f"the attempt moved to {target.value}",
                )
            self.evidence(run.run_id, "api", "api-1", "0.0010", "sonnet" if number % 2 else "haiku")
        return [run.run_id for run in runs]

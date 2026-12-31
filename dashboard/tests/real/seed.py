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
own "Try again" or "Stop this task". `answer` stores an answer through the code the API and the
CLI share, and `work` carries a run again, as the controller does after an answer.
"""

import contextlib
import json
import shutil
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import yaml
from asking import (
    MANY,
    STUCK,
    WORKER_ASKS,
    WORKER_ASKS_DEFAULT,
    WORKER_ASKS_INLINE,
    WORKER_ASKS_LONG,
    WORKER_ASKS_PLAIN,
)
from control_fixture import damage_run_control
from slice_support import GOOD, SLICE, init_repo, scripted

from records_fixture import damage, damage_run
from relay_cli.carry import CarryFrom
from relay_cli.gates import gross_ceiling
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.check_result import Executed, Fault, limit_line
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.deps_types import Prepare
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_controller.worker import Worker
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.carry import CARRY_FILE, CarryRecord, schema_of
from relay_domain.control import Wanted
from relay_domain.events import Actor, ActorKind
from relay_domain.evidence import Evidence
from relay_domain.money import format_usd, to_nanos
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store import held_view
from relay_store.answering import find, record
from relay_store.backend import Backend
from relay_store.dynamo import create_table
from relay_store.s3 import S3Inputs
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
                questions=(
                    AskedQuestion(
                        kind=QuestionKind.CONFLICT,
                        text="The brief and the protected tests disagree. Which should hold?",
                        choices=("Follow the tests", "Follow the brief"),
                    ),
                ),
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
PROVISIONAL = "the attempt did not finish; the most it could spend is counted as held"


HELD_LINES = ["failed: test_reach_of_sink", "failed: <b>test_loop</b> stays text"]


REACH_DIFF = (
    "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n"
    "+reach(start) lists every state reachable from start\n"
)


class CombinedBaseTimesOut:
    """The local runner, except that the combined check's run on the base tree times out."""

    isolated = False

    def __init__(self) -> None:
        self.base_next = False

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Any:
        if definition.expected_diff is None:
            return LOCAL.execute(definition, tree, log)
        if log.parent.name == "combined":
            self.base_next = True
            return LOCAL.execute(definition, tree, log)
        base, self.base_next = self.base_next, False
        if not base:
            return LOCAL.execute(definition, tree, log)
        log.touch()
        return Executed(CheckOutcome.INCONCLUSIVE, None, limit_line(30), Fault.TIMED_OUT)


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

    def submit(
        self,
        project: str,
        at: datetime,
        attempts: int | None = None,
        edit: Callable[[dict[str, Any]], None] | None = None,
        acceptance: dict[str, Any] | None = None,
        before_prepare: Callable[[Path], None] | None = None,
        *,
        fixture: Path = SLICE,
        carry_from: str | None = None,
        merge_untried: bool = False,
    ) -> RunRecord:
        """Prepare a handoff fixture, the local slice unless `fixture` says another, from the
        checkout under `project` and submit it.

        `before_prepare` is given the handoff directory once its files are written. With
        `carry_from` the handoff takes over what that run of this backend accepted. With
        `merge_untried` its carry record says the commits were not tried when it was prepared,
        as one read through the API does.
        """
        directory = self.repo.root / ".relay" / "handoffs" / "slice"
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        manifest = yaml.safe_load((fixture / "run.yaml").read_text())
        manifest["project_id"] = project
        if attempts is not None:
            manifest["execution"]["max_semantic_attempts_per_task"] = attempts
        if edit is not None:
            edit(manifest)
        (directory / "run.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
        checks = json.dumps(acceptance) if acceptance else (fixture / "acceptance.json").read_text()
        (directory / "acceptance.json").write_text(checks)
        (directory / "brief.md").write_text("# Goal\n\nDescribe reach in three places.\n")
        (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
        decision = {"id": "wording", "summary": "Call it reach.", "status": "decided"}
        (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
        if before_prepare is not None:
            before_prepare(directory)
        source = None if carry_from is None else CarryFrom(carry_from, self.backend)
        with self._git():
            prepared = ceiling_of = prepare(directory, self.repo.root, carry_from=source)
            if prepared.ready and merge_untried:
                self._leave_untried(directory)
                prepared = prepare(directory, self.repo.root)
            if not prepared.ready or ceiling_of.manifest is None:
                raise RuntimeError(f"the handoff is not ready: {prepared.problems}")
            key = f"seed-{uuid.uuid4().hex}"
            ceiling = str(gross_ceiling(ceiling_of.manifest, ceiling_of.carried))
            queued = submit(
                directory,
                self.backend.records,
                self.backend.inputs,
                OWNER,
                at,
                key,
                approve_ceiling=ceiling if carry_from else None,
            )
        shutil.rmtree(directory)
        return queued.run

    @staticmethod
    def _leave_untried(directory: Path) -> None:
        path = directory / CARRY_FILE
        record = json.loads(path.read_text())
        version = schema_of(CarryRecord.model_validate(record).carried, True)
        path.write_text(json.dumps({**record, "schema_version": version, "merge_untried": True}))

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
        self,
        project: str,
        started: datetime,
        script: Script = GOOD,
        attempts: int | None = None,
        stored_as_before: bool = False,
        edit: Callable[[dict[str, Any]], None] | None = None,
        worker: Callable[[Workspace], Worker] | None = None,
        acceptance: dict[str, Any] | None = None,
        enduring: bool = False,
        before_prepare: Callable[[Path], None] | None = None,
        fixture: Path = SLICE,
        carry_from: str | None = None,
        merge_untried: bool = False,
        dependencies: Prepare | None = None,
        runner: CheckRunner = LOCAL,
    ) -> RunRecord:
        """Submit, then carry with the scripted worker, as `relay-controller run --script` does.

        With `stored_as_before` the controller keeps the worker's questions as they come and adds
        no stop choice, so the run holds one with no choices, as questions stored before choices
        were required do.
        """
        run = self.submit(
            project,
            started,
            attempts,
            edit,
            acceptance,
            before_prepare,
            fixture=fixture,
            carry_from=carry_from,
            merge_untried=merge_untried,
        )
        self.scripts[run.run_id] = script
        ticks = iter(range(1, 100_000))

        def clock() -> datetime:
            return started + timedelta(seconds=next(ticks))

        with self._git(), self._as_before() if stored_as_before else contextlib.nullcontext():
            return carry(
                self.backend.records,
                self.backend.inputs,
                self.backend.scratch,
                run.run_id,
                worker or scripted(script),
                clock,
                runner=runner,
                evidence=self.backend.evidence,
                enduring=enduring,
                bundles=self.backend.bundles,
                dependencies=dependencies,
            )

    @staticmethod
    @contextlib.contextmanager
    def _as_before() -> Iterator[None]:
        with (
            mock.patch("relay_controller.local.classified", lambda result: result),
            mock.patch("relay_controller.questions.with_stop", lambda choices: choices),
        ):
            yield

    def questions(self) -> dict[str, str]:
        """Four runs that wait on the owner, oldest question first: a worker's question with
        choices, a question without (stored as before), the controller's own after two identical
        failures, and a question of 3000 characters with one choice (stored as before). Every one
        is asked by a real carry."""
        now = datetime.now(UTC)
        made = {
            "choices": self.carried(
                "durations-weeks", now - 40 * MINUTE, self._asking(WORKER_ASKS)
            ),
            "plain": self.carried(
                "iso-durations",
                now - 30 * MINUTE,
                self._asking(WORKER_ASKS_PLAIN),
                stored_as_before=True,
            ),
            "stuck": self.carried("durations-parse", now - 20 * MINUTE, STUCK, attempts=4),
            "long": self.carried(
                "config-loader",
                now - 10 * MINUTE,
                self._asking(WORKER_ASKS_LONG),
                stored_as_before=True,
            ),
        }
        for name, run in made.items():
            assert run.state is RunState.NEEDS_INPUT, (name, run.state)
        self._keep_held(made["stuck"].run_id)
        return {name: run.run_id for name, run in made.items()}

    def _keep_held(self, run_id: str) -> None:
        """Store the owner-only failing-test lines of the controller's stuck question, as the
        controller does when an attempt failed a held-out check."""
        (stuck,) = [
            q for q in self.backend.records.questions(run_id) if q.kind is QuestionKind.STUCK
        ]
        assert stuck.attempt_id is not None
        shown = {"hidden-tests": HELD_LINES}
        self.backend.bundles.keep_held(run_id, stuck.attempt_id, held_view.encoded(shown))

    def default_question(self) -> dict[str, str]:
        """One run, with a default answer after 8 hours, whose worker asked a question that names
        its default, asked by a real carry."""

        def wait(run: dict[str, Any]) -> None:
            run["schema_version"] = "1.3"
            run["execution"]["answer_default_hours"] = 8

        run = self.carried(
            "durations-default",
            datetime.now(UTC) - 5 * MINUTE,
            self._asking(WORKER_ASKS_DEFAULT),
            edit=wait,
        )
        assert run.state is RunState.NEEDS_INPUT, run.state
        return {"defaulted": run.run_id}

    def inline_question(self) -> dict[str, str]:
        """One run whose worker's question lists its options in the text and has no choices, as
        questions stored before the worker lifted them do."""
        run = self.carried(
            "lean-proof", datetime.now(UTC) - 5 * MINUTE, self._asking(WORKER_ASKS_INLINE)
        )
        assert run.state is RunState.NEEDS_INPUT, run.state
        return {"inline": run.run_id}

    def combined_question(self) -> dict[str, str]:
        """One enduring run whose combined check was cut short past its bound, so the controller
        asked about the run, by a real carry."""
        with self._git():
            self.repo.write("expected.diff", REACH_DIFF)
            self.repo.commit("add the expected diff")
        checks = json.loads((SLICE / "acceptance.json").read_text())
        checks["schema_version"] = "1.2"
        (reach,) = [c for c in checks["checks"] if c["id"] == "api-has-reach"]
        reach.update(
            adapter="snapshot",
            argv=["cat", "src/api.txt"],
            expected_diff="expected.diff",
            protected_paths=["expected.diff"],
        )

        def once(run: dict[str, Any]) -> None:
            run["execution"]["max_infrastructure_retries"] = 0

        run = self.carried(
            "durations-combined",
            datetime.now(UTC) - 5 * MINUTE,
            edit=once,
            acceptance=checks,
            enduring=True,
            runner=CombinedBaseTimesOut(),
        )
        assert run.state is RunState.NEEDS_INPUT, run.state
        return {"combined": run.run_id}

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

    def damage_record(self, run_id: str) -> None:
        """Overwrite a stored run record with text that does not load."""
        damage_run(self.backend.records, run_id)

    def damaged_manifest(self) -> str:
        """A running run whose stored manifest does not load. Its project name is its own, so the
        API cannot hold a sound copy of the same inputs."""
        now = datetime.now(UTC)
        run = self.move(
            self.submit("manifest-damaged", now - 6 * MINUTE), RunState.RUNNING, at=now - 5 * MINUTE
        )
        inputs = self.backend.inputs
        assert isinstance(inputs, S3Inputs)
        inputs.client.put_object(
            Bucket=inputs.bucket,
            Key=f"inputs/{run.input_revision}/manifest.json",
            Body=b"{broken",
        )
        return run.run_id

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
        usage: tuple[int, int, int, int] = (5, 3, 40792, 3058),
    ) -> None:
        """Write an attempt's evidence object the way a worker leaves it, so spend shows.

        `usage` is turns, requests, input tokens and output tokens.
        """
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
            turns=usage[0],
            requests=usage[1],
            input_tokens=usage[2],
            output_tokens=usage[3],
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

    def controlled(self) -> dict[str, str]:
        """A paused run, a ready one, and a running one whose stored pause request does not load."""
        now = datetime.now(UTC)
        paused = self.move(
            self.submit("store-paused", now - 5 * MINUTE),
            RunState.RUNNING,
            RunState.PAUSED,
            at=now - 4 * MINUTE,
        )
        ready = self.move(
            self.submit("store-ready", now - 7 * MINUTE),
            RunState.RUNNING,
            RunState.NEEDS_INPUT,
            RunState.PREFLIGHT,
            RunState.READY,
            at=now - 6 * MINUTE,
        )
        damaged = self.move(
            self.submit("store-damaged", now - 6 * MINUTE), RunState.RUNNING, at=now - 5 * MINUTE
        )
        self.backend.control.request(damaged.run_id, Wanted.PAUSED, OWNER, now)
        damage_run_control(self.backend.records, damaged.run_id)
        return {"paused": paused.run_id, "ready": ready.run_id, "damaged": damaged.run_id}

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

    def gave_up(self) -> str:
        """A run a real carry gave up on after its one attempt failed a check."""
        wrong = Step(write={"src/api.txt": "nothing to see\n"}, summary="first try")
        script = Script(tasks={**GOOD.tasks, "api": (wrong,)})
        run = self.carried("supplier-import", datetime.now(UTC) - MINUTE, script, attempts=1)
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

"""What a controller session knows of its run, kept so a task move costs a fixed number of requests."""

from datetime import datetime
from typing import Any

from relay_domain.manifest import BREAKER_TASK
from relay_domain.money import to_nanos
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState
from relay_domain.summary import RunSummary
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.evidence import PROVISIONAL_DETAIL, EvidenceStore, names, parse
from relay_store.records import Records
from relay_store.summary import (
    breaking,
    build,
    kept_nanos,
    last_rationale,
    nanos_of,
    settled_nanos,
)

OPEN = (AttemptState.CLAIMED, AttemptState.RUNNING)


class Tally:
    """The task records, the settled cost per attempt, and the run, as one session has seen them.

    Open attempts are left out of the spend until they end.

    `rebuild` reads everything, and the session calls it at every run move, so a run at rest
    equals a fresh `summarise`. Between run moves a task the session moved is taken as it comes
    back from the store, and an attempt's final evidence is read when the attempt ends.
    """

    def __init__(self, records: Records, evidence: EvidenceStore, run: RunRecord) -> None:
        self.records = records
        self.evidence = evidence
        self.run = run
        self.rationale: str | None = None
        self.tasks: dict[str, TaskRecord] = {}
        self.settled: dict[str, int] = {}
        self.questions: tuple[Question, ...] = ()
        self.carried = 0
        self.stamp: datetime = run.updated_at
        self.started = False
        self.problem: str | None = None

    def rebuild(self, rationale: str | None = None) -> str | None:
        """Read the run, its tasks, its attempts, and its evidence, and seed the tally from them.

        None, or the type of what stopped the evidence being read, in which case the spend is
        the last saved one and the attempts it already holds are not counted again. Nothing is
        taken until every read has succeeded; a read that fails and cannot be covered by the last
        saved summary raises and leaves the tally as it was, still to be rebuilt.
        """
        run_id = self.run.run_id
        run = self.records.run(run_id)
        questions = self.records.questions(run_id)
        tasks = {task.task_id: task for task in self.records.tasks(run_id)}
        attempts = [
            attempt for task_id in tasks for attempt in self.records.attempts(run_id, task_id)
        ]
        stamp = max(
            [run.updated_at, *(t.updated_at for t in tasks.values())]
            + [attempt.updated_at for attempt in attempts]
        )
        settled: dict[str, int]
        problem = None
        try:
            found = settled_nanos(
                self.evidence,
                run_id,
                attempts,
                breaking(tasks.values()),
                kept_nanos(self.records, run_id),
                run.breaker_model_usd,
            )
            settled = {a.attempt_id: found[a.attempt_id] for a in attempts if a.state not in OPEN}
            settled |= {
                name: nanos
                for name, nanos in found.items()
                if name not in settled and name.startswith(f"{BREAKER_TASK}/")
            }
            carried = 0
        except Exception as error:
            last = self.records.summaries([run_id]).get(run_id)
            settled = {a.attempt_id: 0 for a in attempts if a.state not in OPEN}
            known = {
                name: nanos
                for name, nanos in self.settled.items()
                if name.startswith(f"{BREAKER_TASK}/")
            }
            settled |= known
            carried = (
                0 if last is None else max(0, to_nanos(last.settled_usd) - sum(known.values()))
            )
            problem = type(error).__name__
        self.run, self.tasks, self.stamp, self.questions = run, tasks, stamp, questions
        self.settled, self.carried = settled, carried
        self.rationale = rationale
        self.started = True
        self.problem = problem
        return problem

    def asked(self) -> None:
        """Read the run's questions again, after one was asked or answered."""
        self.questions = self.records.questions(self.run.run_id)

    def moved_task(self, task: TaskRecord) -> None:
        self.tasks[task.task_id] = task
        self.stamp = max(self.stamp, task.updated_at)

    def moved_attempt(self, attempt: AttemptRecord) -> None:
        self.stamp = max(self.stamp, attempt.updated_at)

    def knows(self, attempt: AttemptRecord) -> bool:
        return attempt.attempt_id in self.settled

    def ended(self, attempt: AttemptRecord) -> None:
        """Read the attempt's evidence. Only a final record of this attempt is taken; one that is
        absent, damaged, another attempt's, or still provisional leaves the attempt unknown, to be
        read again at its next move. A read that fails raises."""
        found = self.evidence.read_one(attempt.run_id, attempt.task_id, attempt.attempt_id)
        data = None if found is None or found.body is None else parse(found.body)
        if (
            data is None
            or not names(data, attempt.run_id, attempt.task_id, attempt.attempt_id)
            or data.get("detail") == PROVISIONAL_DETAIL
        ):
            return
        self.settled[attempt.attempt_id] = nanos_of(data)

    def spent(self, attempt: AttemptRecord) -> int | None:
        """The settled cost plus the held funds of the attempt's final evidence. None when it is
        absent, damaged, another attempt's, provisional, or cannot be read."""
        data = self._final(attempt)
        if data is None:
            return None
        settled, held = data.get("ledger_nanos"), data.get("held_nanos", 0)
        if any(
            not isinstance(each, int) or isinstance(each, bool) or each < 0
            for each in (settled, held)
        ):
            return None
        return int(settled) + int(held)  # type: ignore[arg-type]

    def held(self, attempt: AttemptRecord) -> int | None:
        """The funds the attempt's final evidence holds. None when it is absent, damaged,
        another attempt's, provisional, or cannot be read."""
        data = self._final(attempt)
        held = None if data is None else data.get("held_nanos", 0)
        return held if isinstance(held, int) and not isinstance(held, bool) and held >= 0 else None

    def refusal_scope(self, attempt: AttemptRecord) -> str | None:
        """The scope the gateway named when it refused the attempt's funds, from the attempt's
        final evidence. None when the attempt was not refused, or the evidence is absent,
        damaged, another attempt's, provisional, or cannot be read."""
        data = self._final(attempt)
        scope = None if data is None else data.get("refusal_scope")
        return scope if isinstance(scope, str) else None

    def refusal_limit_usd(self, attempt: AttemptRecord) -> str | None:
        """The limit in USD the gateway named when it refused the attempt's funds, from the
        attempt's final evidence, or None when it cannot be read."""
        data = self._final(attempt)
        limit = None if data is None else data.get("refusal_limit_usd")
        return limit if isinstance(limit, str) else None

    def _final(self, attempt: AttemptRecord) -> dict[str, Any] | None:
        try:
            found = self.evidence.read_one(attempt.run_id, attempt.task_id, attempt.attempt_id)
        except Exception:
            return None
        data = None if found is None or found.body is None else parse(found.body)
        if (
            data is None
            or not names(data, attempt.run_id, attempt.task_id, attempt.attempt_id)
            or data.get("detail") == PROVISIONAL_DETAIL
        ):
            return None
        return data

    def summary(self) -> RunSummary:
        return build(
            self.run.run_id,
            self.run.state,
            self.tasks.values(),
            self.carried + sum(self.settled.values()),
            self.stamp,
            lambda: self.rationale or last_rationale(self.records, self.run.run_id, self.run.state),
            self.questions,
        )

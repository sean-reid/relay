"""The step that tries to break the combined result once its checks have passed."""

import json
import os
import shlex
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC
from decimal import Decimal
from pathlib import Path
from typing import Literal, NamedTuple

from relay_controller.check_result import Executed
from relay_controller.environments import note_of
from relay_controller.scripted import ModelDeniedError, OutageError
from relay_controller.session import RetryError, Session
from relay_controller.worker import Assignment, AttemptHeldError, Breaker, BreakerCappedError
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.breaker import (
    BreakerRecord,
    BreakerReport,
    Finding,
    Probe,
    ReportedProbe,
    expected_text,
    printed_line,
)
from relay_domain.manifest import BREAKER_TASK, Task, TaskKind
from relay_domain.money import from_nanos, to_nanos
from relay_domain.routes import SMALL_CODE
from relay_domain.tasks import CandidateRecord
from relay_store.errors import DamagedBreakerError
from relay_store.evidence import NOT_STARTED
from relay_store.summary import breaker_key, breaker_spend

PATCH_BYTES = 60_000
LISTED_PATHS = 50
MAX_REPRODUCED = 5
PROBE_SECONDS = 30
LOG_BYTES = 1 << 20
TOTAL_SECONDS = 120
SIGNALLED = 126
GOAL = (
    "Try to break the accepted result. Look for an input that fails, code that special-cases "
    "the inputs the checks use, an assertion that was weakened or deleted, and a check that a "
    "trivial stub passes. Run the checks and your own probes, then report each probe. A probe only counts as "
    "a reproduced break if you give an expected_line the command prints."
)
MONTH_CLOSED = "month_closed"
HELD_OUT = "held out, so its files and text are not shown"
WAITING = "the breaker could not run yet"
Ended = Literal["finished", "capped", "unfinished"]


class Spent(NamedTuple):
    """What one breaker attempt left in evidence: its cost, whether that is only the most it
    could have cost, and how it ended."""

    nanos: int
    up_to: bool
    outcome: str


def _printed(log: Path) -> str:
    try:
        with log.open("rb") as file:
            file.seek(0, os.SEEK_END)
            file.seek(max(0, file.tell() - LOG_BYTES))
            return file.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def attempt_name(number: int) -> str:
    return f"{BREAKER_TASK}-{number}"


def confirms(claimed: int | None, status: int | None, expected: str | None, output: str) -> bool:
    """Whether a rerun that ended with `status` and printed `output` bears out a break the model
    said ended with `claimed`: the same status, and one a failing command gives, and the line
    the model expected. Any command can exit 1 or 2, so the status alone proves nothing; 126, 127
    and 128 and over mean the command did not start or was killed, which any command can be made
    to do."""
    if claimed is None or not 0 < claimed < SIGNALLED or status != claimed:
        return False
    return printed_line(expected, output)


class Breaking(Session):
    def _break(self, candidate: CandidateRecord, definitions: Sequence[CheckDefinition]) -> None:
        """Try to break the candidate and keep what was tried. A break never holds the run back:
        a budget that ran out, a crash or a report that does not load leaves a record. A held
        attempt or an outage that goes away raises a retry, and the step runs again."""
        budget = self.manifest.budget.breaker_model_usd
        breaker = self.worker
        if budget is None or not isinstance(breaker, Breaker):
            return
        try:
            if self.records.breaker(self.run_id) is not None:
                return
        except DamagedBreakerError:
            return
        spends = self._spends(budget)
        if any(each.nanos for each in spends) or self._given_up(spends):
            self._keep(candidate, "unfinished", (), spends)
            return
        number = len(spends) + 1
        task = self._breaker_task(budget, definitions)
        tree = self.workspace.export(candidate.head, attempt_name(number))
        ended: Ended = "finished"
        report = BreakerReport()
        try:
            assignment = Assignment(
                run_id=self.run_id,
                task=task,
                attempt_id=attempt_name(number),
                number=number,
                route_policy=SMALL_CODE,
                rung=0,
                base_commit=candidate.head,
                tree=tree,
                brief=self.brief,
                showing=self._showing(candidate, definitions),
                environment_note=note_of(task.environment, self.installed.get(task.environment)),
                dependencies=self.installed,
            )
            report = breaker.break_result(assignment)
        except BreakerCappedError:
            ended = "capped"
        except (AttemptHeldError, OutageError, ModelDeniedError) as error:
            raise RetryError(str(error), WAITING) from error
        except Exception as error:
            ended = "unfinished"
            self._say(f"the breaker did not finish: {type(error).__name__}")
        finally:
            self.workspace.remove(tree)
        try:
            probes = self._reproduced(report.probes, candidate.head, definitions)
        except Exception:
            probes, ended = (
                tuple(Probe.model_validate(p.model_dump()) for p in report.probes),
                "unfinished",
            )
        self._keep(candidate, ended, probes, self._spends(budget))

    def _keep(
        self,
        candidate: CandidateRecord,
        ended: Ended,
        probes: tuple[Probe, ...],
        spends: list[Spent],
    ) -> None:
        """Save the record once, with what the breaker attempts spent; a record saved by another
        controller first stands."""
        total = sum(each.nanos for each in spends)
        self.records.save_breaker(
            BreakerRecord(
                run_id=self.run_id,
                candidate=candidate.head,
                ended=ended,
                probes=probes,
                spent_usd=from_nanos(total),
                spent_up_to=any(each.up_to for each in spends),
                saved_at=self.clock().astimezone(UTC),
            )
        )
        for number, each in enumerate(spends, 1):
            self.tally.settled[breaker_key(attempt_name(number))] = each.nanos

    def _spends(self, budget: Decimal) -> list[Spent]:
        """What each breaker attempt that left evidence cost, in the order they ran. Evidence that
        cannot be read counts as the whole budget."""
        found: list[Spent] = []
        cap = to_nanos(budget)
        while (
            stored := self.evidence.read_one(
                self.run_id, BREAKER_TASK, attempt_name(len(found) + 1)
            )
        ) is not None:
            try:
                data = json.loads(stored.body or b"")
            except ValueError:
                data = None
            nanos, up_to = breaker_spend(data if isinstance(data, dict) else None, cap)
            outcome = data.get("outcome") if isinstance(data, dict) else None
            found.append(Spent(nanos, up_to, outcome if isinstance(outcome, str) else ""))
        return found

    def _given_up(self, spends: list[Spent]) -> bool:
        """Whether attempts that spent nothing, because the provider was away or denied the model,
        have used up the run's infrastructure retries. A month that was closed does not count: it
        ends by itself. Nor does an attempt whose marker was undone before any model call."""
        failed = sum(1 for each in spends if each.outcome not in (MONTH_CLOSED, NOT_STARTED))
        return failed > self.manifest.execution.max_infrastructure_retries

    def _environment(self, definitions: Sequence[CheckDefinition], command: str = "") -> str:
        """The environment of the checks: the only one the run has, else that of the check whose
        program the command names, else the one most checks run in."""
        names = Counter(item.environment for item in definitions)
        if not names:
            return str(self.manifest.tasks[0].environment)
        if len(names) == 1:
            return next(iter(names))
        words = set(shlex.split(command, posix=True)) if command else set()
        for item in definitions:
            if item.argv and os.path.basename(item.argv[0]) in words:
                return item.environment
        return names.most_common(1)[0][0]

    def _breaker_task(self, budget: Decimal, definitions: Sequence[CheckDefinition]) -> Task:
        return Task(
            id=BREAKER_TASK,
            kind=TaskKind.CODE,
            environment=self._environment(definitions),
            goal=GOAL,
            writable_paths=("**",),
            model_budget_usd=budget,
            route_policy=SMALL_CODE,
            acceptance_checks=tuple(item.id for item in definitions),
        )

    def _showing(self, candidate: CandidateRecord, definitions: Sequence[CheckDefinition]) -> str:
        """What the breaker reads beside the brief: the files the run changed, the commands of
        the checks, and the diff. A held-out check is named and nothing of it is shown."""
        base = self.record.source_commit
        paths = self.workspace.changed_paths(base, candidate.head)
        listed = ", ".join(paths[:LISTED_PATHS]) + (
            f" and {len(paths) - LISTED_PATHS} more" if len(paths) > LISTED_PATHS else ""
        )
        checks = [
            f"- {item.id}: {HELD_OUT}"
            if item.held_out is not None
            else f"- {item.id}: {shlex.join(item.argv) if item.argv else item.adapter.value}"
            for item in definitions
        ]
        patch = self.workspace.patch(base, candidate.head, PATCH_BYTES)
        diff = patch if patch is not None else "The diff is too large to show; read the files."
        return f"Files changed: {listed}\n\nChecks:\n" + "\n".join(checks) + f"\n\nDiff:\n{diff}"

    def _reproduced(
        self, reported: Sequence[ReportedProbe], head: str, definitions: Sequence[CheckDefinition]
    ) -> tuple[Probe, ...]:
        """The probes as kept. The first few `broke` findings are run once more, in the checks'
        sandbox on a fresh export, inside a total time that stays below the lease; the rest stay
        claims. A runner that is not isolated never runs a model's command."""
        sealed = getattr(self.runner, "isolated", False) is True
        until = time.monotonic() + TOTAL_SECONDS
        left = MAX_REPRODUCED
        kept: list[Probe] = []
        for item in reported:
            probe = Probe.model_validate(item.model_dump())
            room = until - time.monotonic()
            if probe.finding is Finding.BROKE and sealed and left > 0 and room > 1:
                left -= 1
                probe = probe.model_copy(
                    update={
                        "reproduced": self._again(
                            probe, head, definitions, min(PROBE_SECONDS, room)
                        )
                    }
                )
            kept.append(probe)
        return tuple(kept)

    def _again(
        self, probe: Probe, head: str, definitions: Sequence[CheckDefinition], seconds: float
    ) -> bool | None:
        """Whether the rerun bears the break out, or None when it cannot say: the model gave no
        status or no line to bear out, or something in the rerun failed, and the finding stays a
        claim."""
        if probe.exit_status is None:
            return None
        if 0 < probe.exit_status < SIGNALLED and not expected_text(probe.expected_line):
            return None
        tree = None
        log = self.directory / "breaker-probe.log"
        try:
            definition = CheckDefinition(
                id="breaker-probe",
                adapter=CheckAdapter.COMMAND,
                version=1,
                environment=self._environment(definitions, probe.command),
                argv=("sh", "-c", probe.command),
                timeout_seconds=max(1, int(seconds)),
            )
            tree = self.workspace.export(head, "breaker-again")
            log.unlink(missing_ok=True)
            done = self.runner.execute(definition, tree, log)
        except Exception:
            return None
        finally:
            if tree is not None:
                self.workspace.remove(tree)
        status = done.status if isinstance(done, Executed) else done[1]
        return confirms(probe.exit_status, status, probe.expected_line, _printed(log))

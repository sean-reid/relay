"""Short attempts by a cheap model to prove a trusted statement and its negation, run before
submit. A statement whose negation is proved is false as written, and one that is proved at once
is likely trivial or vacuous.

A proof counts only when the checks a worker's proof passes pass for it: the same Lean checks of
the task, run on the candidate in the Lean image, with the negated theorem as the trusted
statement of the challenge check. Nothing here judges a proof itself.
"""

import dataclasses
import hashlib
import json
import secrets
import shutil
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from relay_controller.held_out import HeldOutFiles
from relay_controller.lean_checks import (
    LeanRunner,
    run_lean_checks,
    trusted_file,
    trusted_upstream,
)
from relay_controller.lean_negation import Negation, NegationError, negate
from relay_controller.lean_steps import Ended, Plan, shared_steps
from relay_controller.prove_handoff import Handoff
from relay_controller.vet_lean import MARK, MESSAGE, Run, proof_checks
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.manifest import Task
from relay_domain.routes import SMALL_CODE
from relay_domain.vetting import MAX_DETAIL_CHARS, ProofAttempt, StatementAttack
from relay_store.gitio import GitError

DEFAULT_SPEND_USD = Decimal("0.10")
DEFAULT_TURNS = 20
UNTRUSTED = "the trusted statement or one of its upstream files is not in the handoff"
BRIEF = (
    "Try this quickly: you have few turns and a small spending limit. Start with the shortest "
    "proofs, such as `simp`, `omega`, `decide`, `exact` or `constructor`, and stop with status "
    "failed when they do not work instead of searching on."
)


class CannotTryError(Exception):
    """The attempts cannot start: no model key, no endpoint, or no image."""


class Tried(NamedTuple):
    """How an attempt ended: `commit` is the candidate it handed in, None when it handed in none,
    and `detail` says why when that is so. `estimated` means `spent` is the attempt's limit
    because the attempt ended before its spend was settled."""

    commit: str | None
    turns: int
    spent: Decimal
    detail: str = ""
    estimated: bool = False


Attempter = Callable[[Assignment], Tried]
ATTACHED = "relay_tried"


def attach(error: BaseException, tried: Tried) -> None:
    """Carry what an attempt had cost to the caller of an attempt that ended in `error`."""
    setattr(error, ATTACHED, tried)


def attached(error: BaseException) -> Tried | None:
    found = getattr(error, ATTACHED, None)
    return found if isinstance(found, Tried) else None


def statement_key(handoff: Handoff, task_id: str) -> str:
    """A hash of everything an attempt's outcome depends on: the commit and every Lean check of
    the task, whole, but for the instances."""
    checks = [
        item.model_dump(mode="json", exclude={"instances"})
        for item in proof_checks(handoff, task_id)
    ]
    text = json.dumps([handoff.commit, checks], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def _flat(text: str) -> str:
    return " ".join(text.split())[:MAX_DETAIL_CHARS]


def _not_run(outcome: str, detail: str) -> ProofAttempt:
    return ProofAttempt(outcome=outcome, detail=_flat(detail))


def _lines(proof: str, statement: str) -> int:
    """How many lines `proof` has beyond `statement`, counting the `sorry` line it replaced, so
    a one-line proof of a two-line statement is one line long."""

    def count(text: str) -> int:
        return sum(1 for line in text.splitlines() if line.strip())

    return max(count(proof) - count(statement) + 1, 1)


class Attack:
    """The attempts for one handoff. Each runs in a tree of the pinned commit, with `attempter`
    handing the model its assignment, and `runner` checking what comes back."""

    def __init__(
        self,
        handoff: Handoff,
        workspace: Workspace,
        runner: LeanRunner,
        attempter: Attempter,
        evaluate: Run,
        scratch: Path,
        spend_usd: Decimal,
    ) -> None:
        self._handoff = handoff
        self._workspace = workspace
        self._runner = runner
        self._attempter = attempter
        self._evaluate = evaluate
        self._scratch = scratch
        self._spend = spend_usd
        self._serial = 0
        self._cut: ProofAttempt | None = None
        self.partial: StatementAttack | None = None

    def statement(self, task_id: str) -> StatementAttack | None:
        """Both attempts at the task's statement, None for a task with no proof."""
        definitions = proof_checks(self._handoff, task_id)
        steps = shared_steps(definitions)
        if steps is None:
            return None
        held = self._handoff.held_out
        path = trusted_file(steps.challenge, held)
        upstream = trusted_upstream(steps.challenge, held)
        if path is None or upstream is None:
            skipped = _not_run("not_tried", UNTRUSTED)
            return StatementAttack(proof=skipped, negation=skipped)
        key = statement_key(self._handoff, task_id)
        plan = dataclasses.replace(steps, trusted_upstream=upstream)
        text = path.read_text(encoding="utf-8")
        task = next(item for item in self._handoff.manifest.tasks if item.id == task_id)
        self._cut = self.partial = None
        none = _not_run("not_tried", "")
        try:
            proof = self._try("proof", task, definitions, held, text, steps.challenge, False)
        except BaseException:
            self.partial = StatementAttack(proof=self._cut or none, negation=none)
            raise
        try:
            negation = self._negation(task, definitions, plan, text)
        except BaseException:
            self.partial = StatementAttack(proof=proof, negation=self._cut or none)
            raise
        return StatementAttack(proof=proof, negation=negation, statement_key=key)

    def _negation(
        self, task: Task, definitions: list[CheckDefinition], plan: Plan, text: str
    ) -> ProofAttempt:
        challenge = plan.challenge
        try:
            negation = negate(text, challenge.theorem or "")
        except NegationError as error:
            return _not_run("not_stated", str(error))
        problem = self._unstated(plan, negation)
        if problem is not None:
            return _not_run("not_stated", problem)
        directory = self._scratch / "negations" / task.id
        directory.mkdir(parents=True, exist_ok=True)
        statement = directory / Path(challenge.target or "statement.lean").name
        data = negation.statement.encode("utf-8")
        statement.write_bytes(data)
        negated = challenge.model_copy(
            update={
                "theorem": negation.theorem,
                "target_sha256": hashlib.sha256(data).hexdigest(),
            }
        )
        held: HeldOutFiles = {
            **self._handoff.held_out,
            challenge.id: {
                **self._handoff.held_out[challenge.id],
                challenge.target or "": statement,
            },
        }
        swapped = [negated if item.id == challenge.id else item for item in definitions]
        return self._try("negation", task, swapped, held, negation.statement, negated, True)

    def _unstated(self, plan: Plan, negation: Negation) -> str | None:
        """Why Lean does not accept the negation as the negation of the statement, or None."""
        nonce = secrets.token_hex(8)
        text = negation.elaboration.rstrip("\n") + f'\n\n#eval IO.println "{MARK} {nonce} stated"\n'
        step, output = self._evaluate(plan, text)
        if step.ended not in (Ended.PASSED, Ended.TIMED_OUT):
            return step.detail or f"the container {step.ended.value}"
        for line in output.splitlines():
            found = MESSAGE.match(line)
            if found is not None and found.group(2) == "error":
                return f"Lean does not accept it as the negation: {found.group(3)}"
        if f"{MARK} {nonce} stated" not in output.splitlines():
            return "Lean did not finish checking it as the negation"
        return None

    def _try(
        self,
        kind: str,
        task: Task,
        definitions: list[CheckDefinition],
        held: HeldOutFiles,
        statement: str,
        challenge: CheckDefinition,
        rewrite: bool,
    ) -> ProofAttempt:
        """One attempt in a tree of the pinned commit; with `rewrite` the tree's proof file
        first holds `statement`, which is then the statement the proof is checked against."""
        self._serial += 1
        proof_file = str(challenge.proof_file)
        name = f"try-{self._serial}"
        tree = self._workspace.checkout(self._handoff.commit, name)
        try:
            base = self._handoff.commit
            if rewrite:
                (tree / proof_file).write_text(statement, encoding="utf-8")
                base = self._workspace.commit_all(tree, "state the negation")
            assigned = task.model_copy(
                update={
                    "id": f"{task.id}-{kind}",
                    "goal": f"Prove `{challenge.theorem}` in {proof_file}.",
                    "writable_paths": (proof_file,),
                    "model_budget_usd": self._spend,
                    "route_policy": SMALL_CODE,
                    "depends_on": (),
                }
            )
            try:
                tried = self._attempter(
                    Assignment(
                        run_id=f"vet-{self._serial}",
                        task=assigned,
                        attempt_id=f"{assigned.id}-1",
                        number=1,
                        route_policy=SMALL_CODE,
                        rung=0,
                        base_commit=base,
                        tree=tree,
                        brief=BRIEF,
                    )
                )
            except BaseException as error:
                cost = attached(error) or Tried(None, 0, Decimal("0"))
                self._cut = self._ended(cost, "not_proved", "interrupted")
                raise
            if tried.commit is None:
                return self._ended(tried, "not_proved", tried.detail)
            problem, lines = self._checked(
                tried.commit, base, name, definitions, held, proof_file, statement
            )
            return self._ended(tried, "not_proved" if problem else "proved", problem, lines)
        finally:
            self._workspace.remove(tree)

    @staticmethod
    def _ended(tried: Tried, outcome: str, detail: str, lines: int = 0) -> ProofAttempt:
        if tried.estimated:
            detail = f"{detail}; the spend was not settled, so the attempt's limit is counted"
        return ProofAttempt(
            outcome=outcome,
            turns=tried.turns,
            proof_lines=lines,
            spent_usd=tried.spent,
            detail=_flat(detail),
        )

    def _checked(
        self,
        commit: str,
        base: str,
        name: str,
        definitions: list[CheckDefinition],
        held: HeldOutFiles,
        proof_file: str,
        statement: str,
    ) -> tuple[str, int]:
        """Why the candidate is not a proof, empty when it is, and the length of its proof."""
        try:
            changed = self._workspace.changed_paths(base, commit)
        except GitError as error:
            return f"the candidate could not be read: {error}", 0
        if set(changed) - {proof_file}:
            return f"the candidate changed files besides {proof_file}", 0
        tree = self._workspace.export(commit, f"{name}-candidate")
        logs = self._scratch / "logs" / name
        try:
            records = run_lean_checks(
                definitions, tree, commit, logs, "evidence", self._runner, held
            )
            written = (tree / proof_file).read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            return f"the candidate could not be read: {error}", 0
        finally:
            shutil.rmtree(tree, ignore_errors=True)
        failed = [item for item in records if item.outcome is not CheckOutcome.PASSED]
        if failed:
            first = failed[0]
            also = (
                f"; also failed: {', '.join(i.check_id for i in failed[1:])}" if failed[1:] else ""
            )
            return f"{first.check_id}: {first.detail or first.outcome.value}{also}", 0
        return "", _lines(written, statement)

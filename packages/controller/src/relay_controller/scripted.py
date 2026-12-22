"""A worker that plays back prepared file edits per task and attempt."""

import shutil
from collections.abc import Callable
from pathlib import Path

from pydantic import Field, ValidationError

from relay_controller.worker import Assignment
from relay_domain.base import Contract
from relay_domain.breaker import BreakerReport
from relay_domain.identifiers import RelativePath, Slug
from relay_domain.loading import explain, load_json
from relay_domain.questions import AskedQuestion
from relay_domain.results import ProposedDecision, ResultStatus, TaskResult
from relay_domain.review import ReviewVerdict
from relay_domain.splitting import SplitPlan


class Step(Contract):
    write: dict[RelativePath, str] = Field(default_factory=dict)
    delete: tuple[RelativePath, ...] = ()
    status: ResultStatus = ResultStatus.CANDIDATE
    summary: str = Field(default="scripted step", min_length=1)
    uncertainties: tuple[str, ...] = ()
    next_context: str = ""
    questions: tuple[AskedQuestion, ...] = ()
    proposed_decisions: tuple[ProposedDecision, ...] = ()
    crash: bool = False  # the worker is cut off, as by an outage
    too_big: bool = False


class Script(Contract):
    tasks: dict[Slug, tuple[Step, ...]]
    plans: dict[Slug, SplitPlan] = Field(default_factory=dict)
    breaker: BreakerReport | None = None
    breaker_writes: dict[RelativePath, str] = Field(default_factory=dict)
    reviews: dict[Slug, tuple[ReviewVerdict, ...]] = Field(default_factory=dict)


class ScriptError(Exception):
    pass


class WorkerCrashError(RuntimeError):
    pass


class LimitLoweredError(WorkerCrashError):
    """A worker's attempt was killed by a memory limit this machine had lowered: no fault of the
    task, so it is counted with the environment errors and not with the crashes."""


class OutageError(WorkerCrashError):
    """A worker's attempt ended because something it depends on was away or too slow, such as the
    model provider, and the same request goes through once it is back."""


class ProviderRefusedError(OutageError):
    """A worker's attempt ended because the provider refused the attempt's key. A refusal the
    provider's model list does not share can repeat for as long as the key is used, so the
    attempts it ends are counted."""


class SpendLimitError(OutageError):
    """A worker's attempt ended because the provider said a spend limit is reached. It passes when
    the limit is raised or resets, so the attempts it ends are not counted."""


class ModelDeniedError(WorkerCrashError):
    """A worker's attempt ended because the provider denied the key access to the model the attempt
    named. The key works for other models, so the same request fails the same way again."""


def load_script(path: Path) -> Script:
    try:
        return Script.model_validate(load_json(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError) as error:
        raise ScriptError(f"{path.name}: {explain(error)}".replace("\n", " ")) from error


def _inside(tree: Path, name: str, target: Path) -> None:
    if not target.is_relative_to(tree.resolve()):
        raise WorkerCrashError(f"{name} would land outside the working tree")


def _check(tree: Path, step: Step) -> None:
    for name in step.write:
        _inside(tree, name, (tree / name).resolve())
    for name in step.delete:
        target = tree / name
        _inside(tree, name, target.parent.resolve() / target.name)


def _apply(tree: Path, step: Step) -> None:
    _check(tree, step)
    for name, text in step.write.items():
        target = tree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    for name in step.delete:
        target = tree / name
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)


class ScriptedWorker:
    def __init__(self, script: Script, commit: Callable[[Path, str], str]) -> None:
        self._script = script
        self._commit = commit
        self._reviewed: dict[str, int] = {}

    def work(self, assignment: Assignment) -> TaskResult:
        task_id, number = assignment.task.id, assignment.number
        steps = self._script.tasks.get(task_id, ())
        if not 1 <= number <= len(steps):
            return self._result(
                ResultStatus.FAILED,
                f"the script has no step for attempt {number} of {task_id}",
                (),
                None,
                "",
                (),
            )
        step = steps[number - 1]
        if step.crash:
            raise OutageError(f"scripted crash on attempt {number} of {task_id}")
        _apply(assignment.tree, step)
        commit = None
        if step.status is ResultStatus.CANDIDATE:
            commit = self._commit(assignment.tree, f"{task_id}: {step.summary}")
        return self._result(
            step.status,
            step.summary,
            step.uncertainties,
            commit,
            step.next_context,
            step.questions,
            step.proposed_decisions,
            step.too_big,
        )

    def plan(self, assignment: Assignment) -> SplitPlan:
        plan = self._script.plans.get(assignment.task.id)
        if plan is None:
            raise ScriptError(f"the script has no plan for {assignment.task.id}")
        return plan

    def review(self, assignment: Assignment) -> ReviewVerdict:
        task_id = assignment.task.id
        verdicts = self._script.reviews.get(task_id, ())
        seen = self._reviewed.get(task_id, 0)
        if seen >= len(verdicts):
            raise ScriptError(f"the script has no review {seen + 1} of {task_id}")
        self._reviewed[task_id] = seen + 1
        return verdicts[seen]

    def break_result(self, assignment: Assignment) -> BreakerReport:
        if self._script.breaker is None:
            raise ScriptError("the script has no breaker report")
        _apply(assignment.tree, Step(write=self._script.breaker_writes))
        return self._script.breaker

    @staticmethod
    def _result(
        status: ResultStatus,
        summary: str,
        uncertainties: tuple[str, ...],
        commit: str | None,
        next_context: str,
        questions: tuple[AskedQuestion, ...],
        decisions: tuple[ProposedDecision, ...] = (),
        too_big: bool = False,
    ) -> TaskResult:
        return TaskResult(
            status=status,
            summary=summary,
            candidate_commit=commit,
            artifacts=(),
            checks_claimed=(),
            uncertainties=uncertainties,
            proposed_decisions=decisions,
            next_context=next_context,
            questions=questions,
            too_big=too_big,
        )

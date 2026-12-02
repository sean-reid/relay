"""The questions asked about a run's tasks, one per task and code tier, and the text they concern.

The wording is frozen under `WORDING_VERSION`: a change to any sentence below is a new version,
because answers asked under different words cannot be compared.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from relay_domain.advice import TierEstimate, Unasked, UnaskedTask
from relay_domain.manifest import RunManifest, Task, TaskKind
from relay_domain.money import format_usd
from relay_domain.routes import CODE_TIERS, CodeTier
from relay_routing.jev_models import Advice, NoulAnswer, NoulCriteria, NoulQuestion
from relay_routing.wording import (
    MAX_BRIEF_CHARS,
    MAX_GOAL_CHARS,
    MAX_PATH_CHARS,
    MAX_PATHS,
    MAX_TASKS,
)

SEPARATOR = "/"


@dataclass(frozen=True)
class Prompt:
    state: str
    questions: tuple[NoulQuestion, ...]
    brief_cut: bool
    unasked: tuple[UnaskedTask, ...]


def question_id(task_id: str, policy: str) -> str:
    return f"{task_id}{SEPARATOR}{policy}"


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}\n[cut here, after {limit} characters]"


def _paths(task: Task) -> str:
    paths = task.writable_paths
    more = len(paths) - MAX_PATHS
    shown = [p if len(p) <= MAX_PATH_CHARS else f"{p[:MAX_PATH_CHARS]}..." for p in paths]
    listed = ", ".join(shown[:MAX_PATHS])
    return listed if more <= 0 else f"{listed}, and {more} more"


def _task_text(task: Task) -> str:
    return "\n".join(
        [
            f"Task {task.id}",
            f"Kind: {task.kind.value}",
            f"Environment: {task.environment}",
            f"Goal: {_cut(task.goal, MAX_GOAL_CHARS)}",
            f"Writable paths: {_paths(task)}",
        ]
    )


def _state(brief: str, tasks: Sequence[Task], omitted: int) -> str:
    parts = ["Brief", _cut(brief, MAX_BRIEF_CHARS) or "(empty)", "", "Tasks"]
    parts.extend(f"\n{_task_text(task)}" for task in tasks)
    if omitted:
        parts.append(f"\n{omitted} more tasks are not described here.")
    return "\n".join(parts)


def _question(task: Task, tier: CodeTier) -> NoulQuestion:
    limits = f"{tier.max_turns} turns and ${format_usd(task.model_budget_usd)} of model spending"
    return NoulQuestion(
        id=question_id(task.id, tier.policy),
        instructions=(
            f"Task {task.id} is described in the text. Suppose {tier.capability} does it "
            f"alone, with at most {limits}. Will it produce a result that is accepted "
            "within those limits?"
        ),
        criteria=NoulCriteria(
            true=f"{tier.capability} produces an accepted result for task {task.id} within {limits}.",
            false=(
                f"{tier.capability} runs out of turns or spending, or its result for task "
                f"{task.id} is not accepted."
            ),
        ),
    )


def prompt_for(brief: str, manifest: RunManifest) -> Prompt:
    """The text and the questions for a run: the brief, and for each code or proof task its kind,
    environment, goal and writable paths. Documentation tasks and tasks past the first
    `MAX_TASKS` are not asked about. Nothing else of the bundle is read."""
    unasked = [
        UnaskedTask(task_id=task.id, why=Unasked.DOCUMENTATION)
        for task in manifest.tasks
        if task.kind is TaskKind.DOCUMENTATION
    ]
    asked = [task for task in manifest.tasks if task.kind is not TaskKind.DOCUMENTATION]
    unasked.extend(UnaskedTask(task_id=t.id, why=Unasked.TOO_MANY_TASKS) for t in asked[MAX_TASKS:])
    asked = asked[:MAX_TASKS]
    omitted = sum(item.why is Unasked.TOO_MANY_TASKS for item in unasked)
    return Prompt(
        state=_state(brief, asked, omitted),
        questions=tuple(_question(task, tier) for task in asked for tier in CODE_TIERS),
        brief_cut=len(brief.strip()) > MAX_BRIEF_CHARS,
        unasked=tuple(unasked),
    )


def estimates(advice: Advice) -> tuple[TierEstimate, ...]:
    """The probability of an accepted result for each task and tier the service answered."""
    found = []
    for answer in advice.answers:
        if isinstance(answer, NoulAnswer):
            task_id, _, policy = answer.id.partition(SEPARATOR)
            found.append(TierEstimate(task_id=task_id, policy=policy, probability=answer.noul))
    return tuple(found)

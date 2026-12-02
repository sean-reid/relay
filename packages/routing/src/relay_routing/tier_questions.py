"""The questions asked about a run's tasks, one per task and code tier, and the text they concern.

The wording is frozen under `WORDING_VERSION`: a change to any sentence below is a new version,
because answers asked under different words cannot be compared.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from relay_domain.advice import TierEstimate
from relay_domain.manifest import RunManifest, Task
from relay_domain.money import format_usd
from relay_domain.routes import CODE_TIERS, CodeTier
from relay_routing.jev_models import Advice, NoulAnswer, NoulCriteria, NoulQuestion

WORDING_VERSION = "1"
MAX_BRIEF_CHARS = 6000
MAX_BRIEF_BYTES = 4 * MAX_BRIEF_CHARS + 4
MAX_GOAL_CHARS = 1500
MAX_PATHS = 10
MAX_PATH_CHARS = 120
MAX_TASKS = 12
MAX_STATE_CHARS = 45_000
SEPARATOR = "/"


@dataclass(frozen=True)
class Prompt:
    state: str
    questions: tuple[NoulQuestion, ...]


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
    """The text and the questions for a run: the brief, and for each task its kind, environment,
    goal and writable paths. Nothing else of the bundle is read."""
    tasks = manifest.tasks[:MAX_TASKS]
    return Prompt(
        state=_state(brief, tasks, len(manifest.tasks) - len(tasks)),
        questions=tuple(_question(task, tier) for task in tasks for tier in CODE_TIERS),
    )


def estimates(advice: Advice) -> tuple[TierEstimate, ...]:
    """The probability of an accepted result for each task and tier the service answered."""
    found = []
    for answer in advice.answers:
        if isinstance(answer, NoulAnswer):
            task_id, _, policy = answer.id.partition(SEPARATOR)
            found.append(TierEstimate(task_id=task_id, policy=policy, probability=answer.noul))
    return tuple(found)

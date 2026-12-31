"""The names of the gateway's spend scopes, and which budget each one is in an owner's words."""

MONTH = "month:"
RUN = "run:"
TASK = "task:"
POOL = "pool:"
ESCALATED = "escalated:"
ATTEMPT_PREFIX = "attempt:"

BUDGETS = (
    (MONTH, "the month's budget"),
    (RUN, "the run's budget"),
    (TASK, "the task's budget"),
    (ATTEMPT_PREFIX, "the task's budget"),
    (POOL, "the money set aside for stronger models"),
    (ESCALATED, "the task's budget on the stronger model"),
)


def month_scope(month: str) -> str:
    return f"{MONTH}{month}"


def run_scope(run_id: str) -> str:
    return f"{RUN}{run_id}"


def task_scope(run_id: str, task_id: str) -> str:
    return f"{TASK}{run_id}/{task_id}"


def pool_scope(run_id: str) -> str:
    return f"{POOL}{run_id}"


def escalated_scope(run_id: str, task_id: str) -> str:
    return f"{ESCALATED}{run_id}/{task_id}"


def attempt_scope(run_id: str, task_id: str, attempt_id: str) -> str:
    return f"{ATTEMPT_PREFIX}{run_id}/{task_id}/{attempt_id}"


def budget_words(scope: str | None) -> str | None:
    """The budget a scope limits, in plain words, or None for a scope this does not know."""
    for prefix, words in BUDGETS:
        if scope is not None and scope.startswith(prefix):
            return words
    return None

from collections.abc import Callable
from typing import Any

from relay_domain.states import AttemptState, FailureCategory
from relay_store.local import LocalStore


def protecting(check: int, *globs: str) -> Callable[[dict[str, Any]], None]:
    def alter(checks: dict[str, Any]) -> None:
        checks["checks"][check]["protected_paths"] = list(globs)

    return alter


def refused(store: LocalStore, run_id: str, task: str = "api") -> str:
    first, *_ = store.attempts(run_id, task)
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.checks == ()
    return first.detail

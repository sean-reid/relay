"""The sentences relay_store writes for the owner, in the words `relay_domain.words` gives."""

SOME_EVIDENCE_UNREAD = "some of the records of what was done in this run could not be read"

# Why a task of an earlier run is not reused.
NO_BUNDLE_KEPT = "no bundle of its commit was kept"
UPSTREAM_CHANGED = "an upstream task changed"
NO_ORIGIN = "no accepted attempt produced its commit"
NO_DEPENDENCY_RECORD = "its dependencies were not recorded"
BUNDLE_GONE = "its bundle is no longer stored"
BUNDLE_CHANGED = "its stored bundle is not the one that was kept"
COMMIT_NOT_IN_BUNDLE = "its bundle does not hold its commit"
MERGE_CONFLICTS = "it does not apply onto the new source: the merge conflicts"


def no_such_task(from_run: str, task_id: str | None) -> str:
    return f"run {from_run} has no task {task_id}"


def mapped_elsewhere(task_id: str, from_run: str) -> str:
    return f"the carry map gives task {task_id} of run {from_run} to another task"


def split_as_before(from_run: str) -> str:
    return f"split as in run {from_run}"


def ended_otherwise(state: str, from_run: str) -> str:
    return f"it was {state} in run {from_run}"


def dependency_runs_again(task_id: str) -> str:
    return f"its dependency {task_id} runs again"


def no_piece_reused(why: str) -> str:
    return f"none of its sub-tasks could be reused: {why}"


def reused_without_dependency(task_id: str) -> str:
    return f"task {task_id} is reused without a dependency"


def reserved_change(path: str) -> str:
    return f"it changes {path}, which is reserved"


def protected_change(path: str, check_id: str) -> str:
    return f"it changes {path}, which check {check_id} protects"


def source_unread(why: str) -> str:
    return f"the new source could not be read: {why}"


def bundle_unread(why: str) -> str:
    return f"its bundle could not be read: {why}"


def does_not_apply(why: str) -> str:
    return f"it does not apply onto the new source: {why}"

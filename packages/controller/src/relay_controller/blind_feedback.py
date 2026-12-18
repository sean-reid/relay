"""Held-out checks whose feedback pattern can never name a failing test to the worker."""

from collections.abc import Iterable

from relay_controller.held_out import NO_NAME, HeldOutFiles
from relay_controller.held_out_names import declared_names
from relay_domain.acceptance import CheckDefinition


def blind_checks(checks: Iterable[CheckDefinition], files: HeldOutFiles) -> list[str]:
    """The ids of the held-out checks that set a feedback pattern but whose held-out files
    declare no test name the reader for their command can find, the case in which the worker is
    told only that the check failed."""
    return [
        check.id
        for check in checks
        if check.held_out is not None
        and check.feedback_pattern is not None
        and declared_names(check, files.get(check.id, {})) is None
    ]


def blind_warning(check_id: str) -> str:
    return (
        f"check {check_id} sets a feedback pattern, but no test name can be read from its "
        f"held-out files for its command, so the worker is only told that it failed ({NO_NAME})"
    )

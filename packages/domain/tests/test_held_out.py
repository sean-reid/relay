from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import CheckDefinition

BASE: dict[str, Any] = {
    "id": "hidden",
    "adapter": "command",
    "version": 1,
    "environment": "shell@project",
    "argv": ["sh", "run.sh"],
    "timeout_seconds": 30,
}


def test_a_command_check_may_hold_out_a_directory_with_a_pattern() -> None:
    check = CheckDefinition.model_validate(
        BASE | {"held_out": "heldout/iso-tests", "feedback_pattern": r"FAILED \S+"}
    )
    assert (check.held_out, check.feedback_pattern) == ("heldout/iso-tests", r"FAILED \S+")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"adapter": "lean_build", "held_out": "heldout"}, "is not a command check"),
        ({"feedback_pattern": "x"}, "feedback pattern without held-out files"),
        ({"held_out": "heldout", "feedback_pattern": "(x"}, "does not compile"),
        ({"held_out": "../heldout"}, "'..'"),
        ({"held_out": "/heldout"}, "not relative"),
        ({"held_out": "heldout/*"}, "single file"),
    ],
)
def test_a_held_out_check_is_refused_when_it_is_malformed(
    fields: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        CheckDefinition.model_validate(BASE | fields)

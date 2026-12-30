"""The guard flag a review shows for a check: the proof's when there is one, else the definition's."""

from types import SimpleNamespace
from typing import Any

import pytest

from relay_cli.review import _check
from relay_domain.acceptance import CheckDefinition


def definition(**fields: Any) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "c",
            "adapter": "command",
            "version": 1,
            "environment": "shell@project",
            "argv": ["true"],
            "timeout_seconds": 30,
        }
        | fields
    )


def proved(guard: bool) -> Any:
    strength = SimpleNamespace(value="guard" if guard else "strong")
    return SimpleNamespace(
        classification="passes" if guard else "fails",
        strength=strength,
        caution=None,
        rejects=None,
        guard=guard,
    )


@pytest.mark.parametrize("guard", [True, False])
def test_a_command_check_shows_the_guard_flag_of_its_proof(guard: bool) -> None:
    # the definition says the opposite, so only the proof can decide
    found = definition(regression_guard=not guard)
    assert _check("c", {"c": found}, proved(guard))["guard"] is guard


@pytest.mark.parametrize("flag", [True, False])
def test_a_check_with_no_proof_shows_the_flag_of_its_definition(flag: bool) -> None:
    assert _check("c", {"c": definition(regression_guard=flag)}, None)["guard"] is flag


def test_a_check_with_neither_is_not_a_guard() -> None:
    assert _check("c", {}, None)["guard"] is False

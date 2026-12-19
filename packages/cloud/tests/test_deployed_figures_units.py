"""What the platform state says the token function and the API run with."""

import json
from typing import Any

import pytest

from relay_cloud import states


def state(**functions: dict[str, str] | None) -> str:
    resources: list[dict[str, Any]] = []
    for name, variables in functions.items():
        environment = [] if variables is None else [{"variables": variables}]
        resources.append(
            {
                "module": "module.relay",
                "mode": "managed",
                "type": "aws_lambda_function",
                "name": name,
                "instances": [{"attributes": {"environment": environment}}],
            }
        )
    return json.dumps({"resources": resources})


def test_the_limit_is_the_variable_the_token_function_runs_with() -> None:
    assert states.deployed_limit(state(broker={"RELAY_BROKER_HOURLY_LIMIT": "25"}), 40) == 25


@pytest.mark.parametrize("variables", [{}, None])
def test_a_token_function_without_the_variable_runs_with_ten(
    variables: dict[str, str] | None,
) -> None:
    assert states.deployed_limit(state(broker=variables), 40) == 10


@pytest.mark.parametrize("text", [None, state(api={}), '{"resources": []}'])
def test_no_state_or_no_token_function_falls_back_to_the_stored_limit(text: str | None) -> None:
    assert states.deployed_limit(text, 40) == 40


def test_a_value_that_is_not_a_number_falls_back_to_the_stored_limit() -> None:
    assert states.deployed_limit(state(broker={"RELAY_BROKER_HOURLY_LIMIT": "x"}), 40) == 40


def test_the_advice_list_is_the_variable_the_api_runs_with() -> None:
    found = state(api={"RELAY_ROUTING_REPOSITORIES": "octo-org/a,octo-org/b"})
    assert states.deployed_advice(found, ["octo-org/c"]) == ["octo-org/a", "octo-org/b"]


@pytest.mark.parametrize("variables", [{}, {"RELAY_ROUTING_REPOSITORIES": ""}, None])
def test_an_api_function_with_no_list_runs_with_none(variables: dict[str, str] | None) -> None:
    assert states.deployed_advice(state(api=variables), ["octo-org/c"]) == []


@pytest.mark.parametrize("text", [None, state(broker={}), '{"resources": []}'])
def test_no_state_or_no_api_function_falls_back_to_the_stored_list(text: str | None) -> None:
    assert states.deployed_advice(text, ["octo-org/c"]) == ["octo-org/c"]

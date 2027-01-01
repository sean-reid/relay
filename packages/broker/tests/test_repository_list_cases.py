"""The function's reading of the list, over the cases the API's reading is held to as well."""

import json
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from relay_broker.broker import Broker
from relay_store.repository_list import RepositoryList

CASES = json.loads((Path(__file__).parents[3] / "fixtures" / "repository-lists.json").read_text())


class Ssm:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803
        if self.value is None:
            raise ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
        return {"Parameter": {"Value": self.value}}


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_the_function_lists_a_repository_as_the_cases_say(case: dict[str, Any]) -> None:
    broker = Broker(
        None,  # type: ignore[arg-type]
        None,
        "bucket",
        None,  # type: ignore[arg-type]
        RepositoryList(Ssm(case["value"]), "/relay/config/broker_repositories"),
        "http://127.0.0.1:1",
    )
    listed = broker._listed()
    assert listed is not None
    assert ("octo-org/example" in listed) is case["listed"]

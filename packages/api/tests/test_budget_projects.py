from types import SimpleNamespace
from typing import Any

import pytest

from relay_api.budget import _projects
from relay_store.errors import StoreUnavailableError, UnknownRunError


class Records:
    """A store that gives some runs in a batch and answers a lone read as the real one does."""

    def __init__(self, batch: dict[str, str], alone: dict[str, Any]) -> None:
        self.batch, self.alone = batch, alone
        self.read_alone: list[str] = []

    def runs_by_id(self, run_ids: list[str]) -> dict[str, Any]:
        return {run_id: SimpleNamespace(project_id=self.batch[run_id]) for run_id in self.batch}

    def run(self, run_id: str) -> Any:
        self.read_alone.append(run_id)
        found = self.alone[run_id]
        if isinstance(found, Exception):
            raise found
        return SimpleNamespace(project_id=found)


def stores(records: Records) -> Any:
    return SimpleNamespace(records=records)


def test_projects_follow_the_order_of_the_runs_asked_for() -> None:
    records = Records({"a": "one", "b": "two", "c": "one"}, {})
    assert _projects(stores(records), ["c", "a", "b"]) == ["one", "one", "two"]
    assert records.read_alone == []


def test_a_run_the_batch_did_not_return_is_read_alone_and_a_missing_one_is_null() -> None:
    records = Records({"a": "one", "c": "two"}, {"b": UnknownRunError("no run b")})
    assert _projects(stores(records), ["a", "b", "c"]) == ["one", None, "two"]
    assert records.read_alone == ["b"]


def test_a_run_the_batch_left_out_whose_lone_read_raises_fails_the_request() -> None:
    records = Records({"a": "one"}, {"b": StoreUnavailableError("the table did not answer")})
    with pytest.raises(StoreUnavailableError):
        _projects(stores(records), ["a", "b"])


def test_a_run_the_batch_left_out_that_loads_alone_gets_its_project() -> None:
    records = Records({"a": "one"}, {"b": "two"})
    assert _projects(stores(records), ["a", "b"]) == ["one", "two"]

"""agentctl names the runs whose records cannot be read, and resolves a prefix that names one."""

from typing import Any

import pytest

from bundle_fixture import Bundle
from records_fixture import damage_run, submit_run
from relay_cli.remote import runs
from relay_store.backend import Backend
from relay_store.errors import DamagedRecordError
from relay_store.records import resolve

pytestmark = pytest.mark.docker


@pytest.fixture
def bundle() -> Bundle:
    return Bundle()


class Replies:
    def __init__(self, page: dict[str, Any]) -> None:
        self.page = page

    def json(self, method: str, path: str, **_: Any) -> dict[str, Any]:
        return self.page


def test_a_prefix_that_names_a_damaged_run_is_not_reported_as_no_such_run(
    cloud: Backend, bundle: Bundle
) -> None:
    submit_run(cloud.records, bundle, "key-1")
    bad = submit_run(cloud.records, bundle, "key-2")
    damage_run(cloud.records, bad)
    assert resolve(cloud.records, bad[:8]) == bad
    with pytest.raises(DamagedRecordError, match="the record of run"):
        cloud.records.run(bad)


def test_the_remote_listing_carries_the_runs_the_api_could_not_read() -> None:
    page = {"items": [], "next": None, "damaged": ["abc"]}
    assert runs(Replies(page), 10, None, ()) == ([], None, ["abc"])  # type: ignore[arg-type]
    assert runs(Replies({"items": [], "next": None}), 10, None, ())[2] == []  # type: ignore[arg-type]

"""GET /runs and GET /decisions name a run whose record cannot be read, on DynamoDB."""

import pytest
from idp_fixture import FakeIdp
from spend_fixture import queued

from api_server import call
from bundle_fixture import Bundle
from records_fixture import damage_run
from relay_store.backend import Backend

pytestmark = pytest.mark.docker


def test_the_list_names_a_damaged_run_and_still_shows_the_rest(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    good = queued(api, idp, bundle, "key-1")
    bad = queued(api, idp, bundle, "key-2")
    damage_run(cloud.records, bad)
    page = call(api, idp, "GET", "/runs")
    assert page.status_code == 200, page.text
    body = page.json()
    assert [item["run"]["run_id"] for item in body["items"]] == [good]
    assert body["damaged"] == [bad]


def test_a_filtered_page_of_only_damaged_runs_names_them_instead_of_looking_empty(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    bad = queued(api, idp, bundle, "key-1")
    damage_run(cloud.records, bad)
    page = call(api, idp, "GET", "/runs", params={"state": "running"})
    body = page.json()
    assert body["items"] == []
    assert body["damaged"] == [bad]


def test_the_key_is_absent_when_every_run_loads(api: str, idp: FakeIdp, bundle: Bundle) -> None:
    queued(api, idp, bundle, "key-1")
    assert set(call(api, idp, "GET", "/runs").json()) == {"items", "next"}
    assert set(call(api, idp, "GET", "/decisions").json()) == {"items", "next"}


def test_the_decisions_page_names_a_damaged_run(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    bad = queued(api, idp, bundle, "key-1")
    damage_run(cloud.records, bad)
    body = call(api, idp, "GET", "/decisions").json()
    assert body["items"] == []
    assert body["damaged"] == [bad]

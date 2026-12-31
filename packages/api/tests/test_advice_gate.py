"""Which repositories are asked about, the daily cap on a submit's ask, and what a run keeps when
nothing is asked."""

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from advice_fixture import KEY, PARAMETER, advisor, ssm
from idp_fixture import FakeIdp
from local_api import local_api

from api_server import call
from bundle_fixture import Bundle
from fake_jev import FakeJev, Reply
from relay_api.advice import (
    ALL_REPOSITORIES,
    DAILY_LIMIT,
    EXCLUDED,
    KEY_PARAMETER,
    REPOSITORIES,
    Advisor,
    KeySource,
    make_advisor,
)
from relay_api.pass_chance import FLAG, make_pass_chance
from relay_domain.advice import AdviceRecord, NoAdvice
from relay_store.errors import StoreError
from relay_store.local import LocalStore


def post_run(api: str, idp: FakeIdp, sha: str, key: str = "k") -> httpx2.Response:
    return call(
        api, idp, "POST", "/runs", json={"content_sha256": sha}, headers={"Idempotency-Key": key}
    )


def another(goal: str) -> Bundle:
    bundle = Bundle()
    bundle.files["brief.md"] = f"# Goal\n\n{goal}\n".encode()
    return bundle


def stored(store: LocalStore, response: httpx2.Response) -> AdviceRecord:
    assert response.status_code == 201
    assert response.json()["run"]["state"] == "queued"
    held = store.advice(response.json()["run"]["run_id"])
    assert held is not None
    return held


def configured(jev: FakeJev, environ: dict[str, str], client: Any = None) -> Advisor:
    """The advisor the deployed function would build, with only the service's address faked."""
    found = make_advisor({KEY_PARAMETER: PARAMETER, **environ}, client or ssm(KEY)[0])
    found._base_url = jev.url
    return found


@pytest.mark.parametrize(
    ("environ", "repository", "reason"),
    [
        ({}, "owner/repo", NoAdvice.NOT_LISTED),
        ({REPOSITORIES: "owner/repo"}, "Owner/Repo", None),
        ({REPOSITORIES: "owner/repo"}, "owner/other", NoAdvice.NOT_LISTED),
        ({ALL_REPOSITORIES: "1"}, "owner/other", None),
        ({ALL_REPOSITORIES: "0"}, "owner/other", NoAdvice.NOT_LISTED),
        ({REPOSITORIES: ""}, "owner/other", NoAdvice.NOT_LISTED),
        ({ALL_REPOSITORIES: "1", EXCLUDED: "Owner/Secret"}, "owner/secret", NoAdvice.OPTED_OUT),
        ({ALL_REPOSITORIES: "1", EXCLUDED: "owner/secret"}, "Owner/SECRET", NoAdvice.OPTED_OUT),
        ({ALL_REPOSITORIES: "1", EXCLUDED: "owner/secret"}, "owner/secret-two", None),
        ({REPOSITORIES: "owner/repo", EXCLUDED: "owner/repo"}, "owner/repo", NoAdvice.OPTED_OUT),
        ({ALL_REPOSITORIES: "1", EXCLUDED: "owner/secret.git"}, "owner/secret", NoAdvice.OPTED_OUT),
        ({ALL_REPOSITORIES: "1"}, "", NoAdvice.UNIDENTIFIED),
        ({ALL_REPOSITORIES: "1"}, "host/owner/repo", NoAdvice.UNIDENTIFIED),
        ({ALL_REPOSITORIES: "1"}, "owner/repo.git", NoAdvice.UNIDENTIFIED),
    ],
)
def test_the_gate(environ: dict[str, str], repository: str, reason: NoAdvice | None) -> None:
    assert make_advisor(environ).refusal(repository) is reason


def test_a_submit_of_an_unlisted_repository_records_advice_when_all_are_on(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    asking = configured(jev, {ALL_REPOSITORIES: "1"})
    with local_api(tmp_path / "store", idp, advisor=asking) as (api, _, store):
        response = post_run(api, idp, bundle.store_in(store))
        held = stored(store, response)
    assert held.reason is None
    assert held.run_id == response.json()["run"]["run_id"]
    assert {item.task_id for item in held.estimates} == {"rust-implementation", "lean-proof"}
    assert len(jev.requests) == 1


def test_an_opted_out_submit_reads_no_key_and_sends_nothing(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, stubber = ssm(KEY)
    asking = configured(jev, {ALL_REPOSITORIES: "1", EXCLUDED: "owner/repo"}, client)
    with local_api(tmp_path / "store", idp, advisor=asking) as (api, _, store):
        held = stored(store, post_run(api, idp, bundle.store_in(store)))
    assert held.reason is NoAdvice.OPTED_OUT
    assert jev.requests == []
    with pytest.raises(AssertionError):
        stubber.assert_no_pending_responses()


def test_past_the_daily_limit_the_run_is_queued_and_nothing_is_sent(
    tmp_path: Path, idp: FakeIdp, jev: FakeJev
) -> None:
    asking = configured(jev, {ALL_REPOSITORIES: "1", DAILY_LIMIT: "1"})
    with local_api(tmp_path / "store", idp, advisor=asking) as (api, _, store):
        first = stored(store, post_run(api, idp, another("one").store_in(store), "one"))
        second = stored(store, post_run(api, idp, another("two").store_in(store), "two"))
    assert (first.reason, second.reason) == (None, NoAdvice.LIMIT)
    assert len(jev.requests) == 1


def test_the_cap_is_counted_apart_from_the_pass_chance_asks(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    asking = configured(jev, {ALL_REPOSITORIES: "1", DAILY_LIMIT: "1"})
    day = datetime.now(UTC).date().isoformat()
    with local_api(tmp_path / "store", idp, advisor=asking) as (api, _, store):
        owner = store_owner(api, idp, bundle, store)
        assert store.take_ask(owner, day, 1) == 1
        assert store.take_ask(f"advice:{owner}", day, 1) is None


def store_owner(api: str, idp: FakeIdp, bundle: Bundle, store: LocalStore) -> str:
    response = post_run(api, idp, bundle.store_in(store))
    assert stored(store, response).reason is None
    return store.events(response.json()["run"]["run_id"])[0].actor.id


def test_a_count_that_cannot_be_taken_sends_nothing_and_does_not_fail_the_submit(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    jev: FakeJev,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def damaged(*_: Any) -> int:
        raise StoreError("the ask count is damaged")

    asking = configured(jev, {ALL_REPOSITORIES: "1"})
    with local_api(tmp_path / "store", idp, advisor=asking) as (api, _, store):
        monkeypatch.setattr(store, "take_ask", damaged)
        held = stored(store, post_run(api, idp, bundle.store_in(store)))
    assert held.reason is NoAdvice.FAILED
    assert jev.requests == []


def test_a_rate_limited_service_is_unavailable_and_asked_once(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    jev.script(Reply(status=429, headers={"Retry-After": "30"}))
    asking = configured(jev, {ALL_REPOSITORIES: "1"})
    with local_api(tmp_path / "store", idp, advisor=asking) as (api, _, store):
        started = time.monotonic()
        held = stored(store, post_run(api, idp, bundle.store_in(store)))
    assert time.monotonic() - started < 10
    assert held.reason is NoAdvice.UNAVAILABLE
    assert len(jev.requests) == 1


def test_a_service_that_is_down_is_unavailable(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle
) -> None:
    asking = make_advisor({ALL_REPOSITORIES: "1", KEY_PARAMETER: PARAMETER}, ssm(KEY)[0])
    asking._base_url = "http://127.0.0.1:1"
    with local_api(tmp_path / "store", idp, advisor=asking) as (api, _, store):
        held = stored(store, post_run(api, idp, bundle.store_in(store)))
    assert held.reason is NoAdvice.UNAVAILABLE


@pytest.mark.parametrize(
    ("excluded", "reason"), [("", None), ("owner/repo", "opted_out")], ids=["all", "opted out"]
)
def test_the_pass_chance_route_follows_the_gate(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    jev: FakeJev,
    excluded: str,
    reason: str | None,
) -> None:
    asking = configured(jev, {ALL_REPOSITORIES: "1", EXCLUDED: excluded})
    chances = make_pass_chance({FLAG: "1"}, asking)
    with local_api(tmp_path / "store", idp, pass_chance=chances) as (api, _, store):
        sha = bundle.store_in(store)
        body = {
            "manifest": store.manifest(sha).model_dump(mode="json"),
            "brief": bundle.files["brief.md"].decode(),
        }
        reply = call(api, idp, "POST", "/advice/estimate", json=body)
    assert reply.status_code == 200, reply.text
    assert reply.json()["reason"] == reason
    assert len(jev.requests) == (reason is None)


@pytest.mark.parametrize(
    ("advising", "sends"),
    [
        (Advisor(frozenset(), None), False),
        (Advisor(frozenset({"owner/repo"}), None), False),
        (Advisor(frozenset({"owner/repo"}), KeySource(PARAMETER)), True),
        (Advisor(frozenset(), KeySource(PARAMETER), all_repositories=True), True),
        (
            Advisor(frozenset(), KeySource(PARAMETER), all_repositories=True, daily_limit=0),
            False,
        ),
    ],
    ids=["nothing set", "no key named", "listed", "all", "limit zero"],
)
def test_the_spend_history_says_whether_a_submit_would_send(
    tmp_path: Path, idp: FakeIdp, advising: Advisor, sends: bool
) -> None:
    with local_api(tmp_path / "store", idp, advisor=advising) as (api, _, _):
        plain = call(api, idp, "GET", "/history/spend").json()
        named = call(api, idp, "GET", "/history/spend?repository=owner/repo").json()
    assert "advice_sends" not in plain
    assert named["advice_sends"] is sends


def test_advice_on_one_repository_alone_needs_no_other_setting(jev: FakeJev) -> None:
    client, _ = ssm(KEY)
    assert advisor(jev, client).sends("owner/repo") is True

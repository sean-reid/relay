"""POST /advice/estimate and the estimate a run view carries, over the file store, through the
real app and its guard, with the classification service played by the local wire fake."""

from pathlib import Path

from advice_fixture import KEY, advisor, ssm
from idp_fixture import FakeIdp
from local_api import local_api
from pass_chance_fixture import ask, body, estimated, on, queue_run

from api_server import call
from bundle_fixture import Bundle
from fake_jev import FakeJev, Reply
from relay_api.pass_chance import FLAG, make_pass_chance
from relay_domain.advice import NoAdvice, PassChanceReply
from relay_domain.routes import CODE_TIERS


def test_the_route_is_off_unless_the_deployment_sets_the_flag(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    advising = advisor(jev, client)
    for value in ("", "0", "no"):
        assert make_pass_chance({FLAG: value}, advising) is None
    assert make_pass_chance({}, advising) is None
    with local_api(tmp_path / "store", idp, advisor=advising) as (api, _, _):
        refused = ask(api, idp, bundle)
    assert refused.status_code == 404
    assert refused.json()["error"]["code"] == "pass_chance_off"
    assert jev.requests == []


def test_a_listed_handoff_gets_each_code_task_on_each_tier_and_a_repeat_is_not_asked_again(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, stubber = ssm(KEY)
    with local_api(tmp_path / "store", idp, pass_chance=on(advisor(jev, client))) as (api, _, _):
        first = ask(api, idp, bundle)
        second = ask(api, idp, bundle)
        other = ask(api, idp, bundle, brief="# Goal\n\nSomething else.\n")
    stubber.assert_no_pending_responses()
    assert first.status_code == 200, first.text
    reply = PassChanceReply.model_validate(first.json())
    assert reply.reason is None
    assert reply.cached is False
    assert reply.model == "jev-1.14.0"
    tasks = ["rust-implementation", "lean-proof"]
    assert [(e.task_id, e.policy) for e in reply.estimates] == [
        (task, tier.policy) for task in tasks for tier in CODE_TIERS
    ]
    assert PassChanceReply.model_validate(second.json()).cached is True
    assert second.json() | {"cached": False} == first.json()
    assert PassChanceReply.model_validate(other.json()).cached is False
    assert len(jev.requests) == 2
    assert jev.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert "Implement the reachability API." in jev.requests[0]["body"]["state"]


def test_a_repository_off_the_list_is_not_asked(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    advising = advisor(jev, client, repositories=("someone/else",))
    with local_api(tmp_path / "store", idp, pass_chance=on(advising)) as (api, _, _):
        found = ask(api, idp, bundle)
    reply = PassChanceReply.model_validate(found.json())
    assert reply.reason is NoAdvice.NOT_LISTED
    assert reply.estimates == ()
    assert "not on the list" in str(reply.reason_text)
    assert jev.requests == []


def test_a_failed_ask_is_not_kept_and_the_next_one_asks_again(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    jev.script(Reply(status=500))
    with local_api(tmp_path / "store", idp, pass_chance=on(advisor(jev, client))) as (api, _, _):
        failed = PassChanceReply.model_validate(ask(api, idp, bundle).json())
        again = PassChanceReply.model_validate(ask(api, idp, bundle).json())
    assert failed.reason is NoAdvice.UNAVAILABLE
    assert again.reason is None
    assert again.cached is False
    assert len(jev.requests) == 2


def test_the_route_needs_a_login_and_a_manifest_that_names_the_brief(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    with local_api(tmp_path / "store", idp, pass_chance=on(advisor(jev, client))) as (api, _, _):
        anonymous = call(
            api, idp, "POST", "/advice/estimate", token="not-a-token", json=body(bundle)
        )
        elsewhere = body(bundle)
        elsewhere["manifest"]["brief"] = "notes/other.md"
        wrong = call(api, idp, "POST", "/advice/estimate", json=elsewhere)
        empty = call(api, idp, "POST", "/advice/estimate", json={"brief": "x"})
    assert anonymous.status_code == 401
    assert wrong.status_code == 400
    assert empty.status_code == 400
    assert jev.requests == []


def test_a_request_with_too_little_time_left_is_answered_as_a_deadline_and_not_asked(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    with local_api(
        tmp_path / "store", idp, pass_chance=on(advisor(jev, client)), request_seconds=1.0
    ) as (api, _, _):
        found = ask(api, idp, bundle)
    assert PassChanceReply.model_validate(found.json()).reason is NoAdvice.DEADLINE
    assert jev.requests == []


def test_a_run_view_carries_the_estimate_it_was_submitted_with_only_when_the_flag_is_on(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    advising = advisor(jev, client)
    with local_api(tmp_path / "store", idp, advisor=advising) as (api, _, store):
        run_id = queue_run(api, idp, estimated(bundle).store_in(store))
        quiet = call(api, idp, "GET", f"/runs/{run_id}")
    assert "estimate" not in quiet.json()
    with local_api(tmp_path / "store", idp, pass_chance=on(advising)) as (api, _, _):
        shown = call(api, idp, "GET", f"/runs/{run_id}")
    found = shown.json()["estimate"]
    assert found["advice"]["model"] == "jev-1.14.0"
    assert found["as_of"] == "2026-12-12"
    assert [(t["id"], t["pass_chance"], t["low_usd"], t["high_usd"]) for t in found["tasks"]] == [
        (task["id"], 0.8, "0.10", "0.40") for task in found["tasks"]
    ]
    assert len(found["tasks"]) == 3


def test_a_run_view_leaves_out_an_estimate_for_another_handoff_and_a_run_without_one(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    stale, bare = estimated(Bundle(), commit="f" * 40), Bundle()
    bare.files["attachments/more.txt"] = b"x"
    with local_api(tmp_path / "store", idp, pass_chance=on(advisor(jev, client))) as (
        api,
        _,
        store,
    ):
        runs = [
            queue_run(api, idp, stale.store_in(store), "k1"),
            queue_run(api, idp, bare.store_in(store), "k2"),
        ]
        shown = [call(api, idp, "GET", f"/runs/{run_id}").json() for run_id in runs]
    assert all("estimate" not in found for found in shown)
    assert all(found["run"]["run_id"] == run_id for found, run_id in zip(shown, runs, strict=True))

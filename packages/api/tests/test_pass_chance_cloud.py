"""POST /advice/estimate and the run view's estimate over DynamoDB and S3."""

from datetime import UTC, datetime

import pytest
from advice_fixture import KEY, advisor, ssm
from idp_fixture import SUB, FakeIdp
from pass_chance_fixture import ask, brief_of, estimated, on
from spend_fixture import queued

from api_server import call, make_app, serve
from bundle_fixture import Bundle
from fake_jev import FakeJev
from relay_domain.advice import PassChanceReply
from relay_store.backend import Backend

pytestmark = pytest.mark.docker


def test_the_route_asks_once_and_the_run_view_reads_the_estimate_kept_in_s3(
    cloud: Backend, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    advising = advisor(jev, client)
    app = make_app(cloud, idp, pass_chance=on(advising))
    with serve(app) as api:
        first = ask(api, idp, bundle)
        second = ask(api, idp, bundle)
        run_id = queued(api, idp, estimated(bundle), "k")
        shown = call(api, idp, "GET", f"/runs/{run_id}")
    assert PassChanceReply.model_validate(first.json()).cached is False
    assert PassChanceReply.model_validate(second.json()).cached is True
    assert len(jev.requests) == 1
    found = shown.json()["estimate"]
    assert found["advice"]["model"] == "jev-1.14.0"
    assert {task["pass_chance"] for task in found["tasks"]} == {0.8}


def test_the_daily_limit_holds_over_the_dynamodb_counter_and_the_cost_is_added(
    cloud: Backend, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    day = datetime(2026, 12, 13, 22, 0, tzinfo=UTC)
    asking = on(advisor(jev, client), daily_limit=2, clock=lambda: day)
    with serve(make_app(cloud, idp, pass_chance=asking)) as api:
        found = [ask(api, idp, bundle, brief=brief_of(number)) for number in range(4)]
    assert [item.status_code for item in found] == [200, 200, 429, 429]
    assert found[2].json()["error"]["code"] == "ask_limit"
    assert len(jev.requests) == 2
    item = cloud.records.client.get_item(  # type: ignore[attr-defined]
        TableName=cloud.records.table_name,  # type: ignore[attr-defined]
        Key={"pk": {"S": f"ASKS#{SUB}"}, "sk": {"S": "2026-12-13"}},
    )["Item"]
    cost = PassChanceReply.model_validate(found[0].json()).usage
    assert cost is not None
    assert int(item["calls"]["N"]) == 2
    assert int(item["cost_nanos"]["N"]) == 2 * cost.cost_nanos

"""POST /advice/estimate and the run view's estimate over DynamoDB and S3."""

import pytest
from advice_fixture import KEY, advisor, ssm
from idp_fixture import FakeIdp
from pass_chance_fixture import ask, estimated, on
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

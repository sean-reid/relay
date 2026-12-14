"""What a pass-chance ask may cost: the daily limit, one call for identical asks at once, the
spend log line, and the estimate view read once per run. Over the file store."""

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from advice_fixture import KEY, advisor, ssm
from idp_fixture import SUB, FakeIdp
from local_api import local_api, local_app
from pass_chance_fixture import ask, brief_of, estimated, on, queue_run

from api_server import call, serve
from bundle_fixture import Bundle
from fake_jev import FakeJev
from relay_domain.advice import PassChanceReply

DAY = datetime(2026, 12, 13, 22, 0, tzinfo=UTC)


def test_the_asks_past_the_daily_limit_answer_429_with_the_reset_and_reach_nobody(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    now = [DAY]
    asking = on(advisor(jev, client), daily_limit=3, clock=lambda: now[0])
    with local_api(tmp_path / "store", idp, pass_chance=asking) as (api, _, _):
        answers = [ask(api, idp, bundle, brief=brief_of(number)) for number in range(5)]
        cached = ask(api, idp, bundle, brief=brief_of(0))
        now[0] += timedelta(hours=3)
        next_day = ask(api, idp, bundle, brief=brief_of(9))
    assert [found.status_code for found in answers] == [200, 200, 200, 429, 429]
    refused = answers[3]
    assert refused.json()["error"]["code"] == "ask_limit"
    assert "2026-12-14T00:00:00+00:00" in refused.json()["error"]["message"]
    assert refused.headers["Retry-After"] == str(2 * 3600)
    assert cached.status_code == 200
    assert next_day.status_code == 200
    assert len(jev.requests) == 4


def test_failed_asks_and_new_briefs_all_count_but_a_repository_off_the_list_does_not(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    off = on(advisor(jev, client, repositories=("some/other",)), daily_limit=1)
    with local_api(tmp_path / "store", idp, pass_chance=off) as (api, _, _):
        found = [ask(api, idp, bundle, brief=brief_of(number)) for number in range(4)]
    assert [item.status_code for item in found] == [200] * 4
    assert jev.requests == []


def test_identical_asks_at_once_share_one_call(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    jev.hold_seconds = 0.4
    results: list[PassChanceReply] = []
    lock = threading.Lock()
    with local_api(tmp_path / "store", idp, pass_chance=on(advisor(jev, client))) as (api, _, _):

        def one() -> None:
            found = PassChanceReply.model_validate(ask(api, idp, bundle).json())
            with lock:
                results.append(found)

        threads = [threading.Thread(target=one) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert len(jev.requests) == 1
    assert sorted(item.cached for item in results) == [False] + [True] * 5


def test_an_uncached_ask_logs_its_cost_and_adds_it_to_the_day(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    lines: list[str] = []
    asking = on(advisor(jev, client), clock=lambda: DAY, log=lines.append)
    with local_api(tmp_path / "store", idp, pass_chance=asking) as (api, _, store):
        first = PassChanceReply.model_validate(ask(api, idp, bundle).json())
        ask(api, idp, bundle)
        kept = next((store.root / "asks").glob("*.json")).read_text()
    assert first.usage is not None
    assert len(lines) == 1
    line = json.loads(lines[0])
    assert line["msg"] == "pass_chance_ask"
    assert line["principal"] == SUB
    assert line["cost_nanos"] == first.usage.cost_nanos > 0
    assert line["calls_today"] == 1
    assert len(line["manifest"]) == 64
    assert json.loads(kept) == {"calls": 1, "cost_nanos": first.usage.cost_nanos}


def test_a_run_views_estimate_is_read_from_the_inputs_once_however_often_it_is_polled(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    asking = on(advisor(jev, client))
    with local_api(tmp_path / "store", idp, pass_chance=asking) as (_, backend, store):
        app = local_app(backend, store, idp, pass_chance=asking)
        with serve(app) as api:
            run_id = queue_run(api, idp, estimated(bundle).store_in(store))
            inputs = app.state.services.inputs
            before = inputs.input_file.call_count
            views = [call(api, idp, "GET", f"/runs/{run_id}").json() for _ in range(4)]
            reads = inputs.input_file.call_count - before
    assert all(view["estimate"]["advice"]["model"] == "jev-1.14.0" for view in views)
    assert reads == 1

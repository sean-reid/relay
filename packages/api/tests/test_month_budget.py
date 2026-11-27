import json
import time
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from idp_fixture import FakeIdp
from spend_fixture import NOW_MONTH, attempted, evidence, keep, queued

import s3_server
from api_server import call, make_app, serve, silent_server
from bundle_fixture import Bundle
from relay_api.guard import REQUEST_SECONDS
from relay_domain.money import from_nanos
from relay_domain.states import AttemptState
from relay_store.backend import Backend
from relay_store.evidence_s3 import S3Evidence
from relay_worker.spend import prior_spend

pytestmark = pytest.mark.docker

OTHER_MONTH = "2020-01"


def budget(api: str, idp: FakeIdp, **params: str) -> Any:
    return call(api, idp, "GET", "/budget", params=params)


def seed(api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend) -> tuple[str, str]:
    first = queued(api, idp, bundle, "first")
    second = queued(api, idp, bundle, "second")
    attempted(cloud, first, 1)
    attempted(cloud, first, 2, task_id="lean-proof")
    attempted(cloud, second, 1, AttemptState.REJECTED)
    keep(cloud, evidence(first, "rust-implementation", 1, settled="0.0792"))
    keep(cloud, evidence(first, "lean-proof", 2, settled="0.0100", model="small-model"))
    keep(cloud, evidence(second, "rust-implementation", 1, settled="0.0084", held="0.5"))
    keep(cloud, evidence(second, "lean-proof", 1, settled="9", month=OTHER_MONTH))
    return first, second


def test_a_month_is_summed_by_model_and_run_in_exact_decimals(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    first, second = seed(api, idp, bundle, cloud)
    response = budget(api, idp)
    assert response.status_code == 200
    assert response.json() == {
        "month": NOW_MONTH,
        "limit_usd": None,
        "settled_usd": "0.0976",
        "held_usd": "0.50",
        "attempts": 3,
        "accepted": 2,
        "by_model": [
            {
                "model": "claude-sonnet-5-5",
                "settled_usd": "0.0876",
                "held_usd": "0.50",
                "attempts": 2,
            },
            {"model": "small-model", "settled_usd": "0.01", "held_usd": "0.00", "attempts": 1},
        ],
        "by_run": [
            {
                "run_id": first,
                "project_id": "finite-model-demo",
                "settled_usd": "0.0892",
                "held_usd": "0.00",
                "attempts": 2,
            },
            {
                "run_id": second,
                "project_id": "finite-model-demo",
                "settled_usd": "0.0084",
                "held_usd": "0.50",
                "attempts": 1,
            },
        ],
        "unusable": 0,
    }


def test_another_month_is_selected_with_the_month_parameter(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    seed(api, idp, bundle, cloud)
    body = budget(api, idp, month=OTHER_MONTH).json()
    assert (body["month"], body["settled_usd"], body["attempts"]) == (OTHER_MONTH, "9.00", 1)
    empty = budget(api, idp, month="2019-12").json()
    assert (empty["settled_usd"], empty["by_model"], empty["by_run"]) == ("0.00", [], [])


@pytest.mark.parametrize("month", ["2026-13", "2026-1", "november", "2026-11-01", "2026-00"])
def test_a_malformed_month_is_a_400(api: str, idp: FakeIdp, month: str) -> None:
    response = budget(api, idp, month=month)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"


def test_a_record_without_a_month_counts_toward_the_current_month_only(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = queued(api, idp, bundle, "unstamped")
    keep(cloud, evidence(run, "rust-implementation", 1, settled="1.25", month=None))
    assert budget(api, idp).json()["settled_usd"] == "1.25"
    assert budget(api, idp, month=OTHER_MONTH).json()["settled_usd"] == "0.00"


def test_the_month_sum_equals_what_the_worker_counts_from_the_same_records(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    first, second = seed(api, idp, bundle, cloud)
    keep(cloud, evidence(second, "lean-proof", 2, settled="0.000000001", month=None))
    body = budget(api, idp).json()
    api_nanos = int(
        (Decimal(body["settled_usd"]) + Decimal(body["held_usd"])).scaleb(9).to_integral_value()
    )
    spend = prior_spend(cloud.evidence, first, ["rust-implementation"], NOW_MONTH, lambda _: None)
    assert api_nanos == spend.month_nanos
    assert from_nanos(spend.month_nanos) == Decimal("0.5976000010")


def test_a_damaged_record_is_counted_as_unusable_and_left_out_of_the_sums(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = queued(api, idp, bundle, "damaged")
    keep(cloud, evidence(run, "rust-implementation", 1, settled="2"))
    cloud.evidence.write(run, "rust-implementation", "rust-implementation-2", b"{not json")
    wrong = json.loads(evidence(run, "rust-implementation", 3, settled="5").model_dump_json())
    wrong["ledger_nanos"] = "5"
    cloud.evidence.write(
        run, "rust-implementation", "rust-implementation-3", json.dumps(wrong).encode()
    )
    body = budget(api, idp).json()
    assert (body["settled_usd"], body["attempts"], body["unusable"]) == ("2.00", 1, 2)


def test_evidence_that_could_not_be_read_is_a_503_with_retry_after(
    idp: FakeIdp, cloud: Backend
) -> None:
    away = S3Evidence("bucket", s3_server.client_for(s3_server.closed_endpoint()))
    with serve(make_app(replace(cloud, evidence=away), idp)) as api:
        response = budget(api, idp)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.json()["error"]["code"] == "store_unavailable"
    assert "settled_usd" not in response.text


def test_a_stalled_evidence_store_ends_the_request_as_503_inside_the_budget(
    idp: FakeIdp, cloud: Backend
) -> None:
    with silent_server() as stalled:
        slow = S3Evidence("bucket", s3_server.client_for(stalled, read_timeout=2))
        app = make_app(replace(cloud, evidence=slow), idp, request_seconds=2.0)
        with serve(app) as api:
            started = time.monotonic()
            response = budget(api, idp)
            elapsed = time.monotonic() - started
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert elapsed < 8.0, f"{elapsed:.1f} s"


def test_evidence_the_store_refuses_to_read_is_a_500_and_no_sum(
    idp: FakeIdp, cloud: Backend
) -> None:
    assert isinstance(cloud.evidence, S3Evidence)
    denied = S3Evidence(cloud.evidence.bucket, cloud.evidence.client)

    def deny(params: dict[str, Any], **_: object) -> Any:
        error = {"Error": {"Code": "AccessDenied", "Message": "no"}}
        meta = {"ResponseMetadata": {"HTTPStatusCode": 403}}
        return SimpleNamespace(status_code=403, headers={}), error | meta

    denied.client.meta.events.register("before-call.s3.ListObjectsV2", deny)
    with serve(make_app(replace(cloud, evidence=denied), idp)) as api:
        response = budget(api, idp)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "settled_usd" not in response.text


def test_the_configured_limit_is_reported_as_a_canonical_decimal(
    idp: FakeIdp, cloud: Backend
) -> None:
    with serve(make_app(cloud, idp, month_limit_usd="250.00")) as api:
        assert budget(api, idp).json()["limit_usd"] == "250.00"


def test_a_month_of_500_records_answers_inside_the_request_budget(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    runs = [queued(api, idp, bundle, f"load-{number}") for number in range(5)]
    for run_id in runs:
        for task in range(10):
            for number in range(1, 11):
                keep(cloud, evidence(run_id, f"task-{task}", number, settled="0.01"))
    started = time.monotonic()
    response = budget(api, idp)
    elapsed = time.monotonic() - started
    print(f"GET /budget over 500 records: {elapsed:.2f} s")
    body = response.json()
    assert (response.status_code, body["attempts"], body["settled_usd"]) == (200, 500, "5.00")
    assert len(body["by_run"]) == 5
    assert elapsed < REQUEST_SECONDS

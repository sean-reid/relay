"""The report an owner reads carries what the breaker tried, and the run detail the dashboard
reads carries it for a run with a breaker budget."""

from decimal import Decimal

import pytest
import yaml
from idp_fixture import FakeIdp
from spend_fixture import queued

from api_server import call
from bundle_fixture import Bundle
from records_fixture import T0
from relay_domain.breaker import BreakerRecord, Finding, Probe
from relay_domain.loading import load_yaml
from relay_store.backend import Backend

pytestmark = pytest.mark.docker


def found_for(run_id: str, head: str) -> BreakerRecord:
    again = Probe(
        command="pytest -k edge", exit_status=1, finding=Finding.BROKE, reproduced=True, detail="x"
    )
    claim = Probe(command="ls", finding=Finding.SPECIAL_CASED, detail="Branches on 3.")
    return BreakerRecord(
        run_id=run_id, candidate=head, ended="finished", probes=(claim, again), saved_at=T0
    )


def with_breaker(bundle: Bundle) -> None:
    run = load_yaml(bundle.files["run.yaml"].decode())
    run["schema_version"] = "1.4"
    run["budget"]["breaker_model_usd"] = "0.40"
    bundle.files["run.yaml"] = yaml.safe_dump(run, sort_keys=False).encode()


def test_the_report_in_both_forms_lists_the_probes_and_a_run_without_a_budget_has_no_detail(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "probed")
    cloud.records.save_breaker(found_for(run_id, "e" * 40))
    report = call(api, idp, "GET", f"/runs/{run_id}/report").json()
    assert [p["finding"] for p in report["breaker"]["probes"]] == ["special_cased", "broke"]
    assert report["breaker"]["probes"][1]["reproduced"] is True
    text = call(api, idp, "GET", f"/runs/{run_id}/report", headers={"Accept": "text/markdown"}).text
    assert "A model tried to break the candidate" in text
    assert text.index("broke (failed again") < text.index("special_cased (claimed")
    assert "breaker" not in call(api, idp, "GET", f"/runs/{run_id}").json()


def test_a_run_whose_breaker_did_not_run_has_a_no_section_and_no_heading(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "plain")
    assert "breaker" not in call(api, idp, "GET", f"/runs/{run_id}/report").json()
    text = call(api, idp, "GET", f"/runs/{run_id}/report", headers={"Accept": "text/markdown"}).text
    assert "## Breaker" not in text


def test_a_run_with_a_budget_and_a_record_shows_its_probes_in_order(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    with_breaker(bundle)
    run_id = queued(api, idp, bundle, "budgeted")
    nothing = Probe(command="make lint", finding=Finding.NOTHING_FOUND)
    missed = Probe(
        command="pytest -k flaky", exit_status=0, finding=Finding.BROKE, reproduced=False
    )
    record = found_for(run_id, "e" * 40)
    cloud.records.save_breaker(
        record.model_copy(
            update={
                "probes": (nothing, missed, *record.probes),
                "spent_usd": Decimal("0.31"),
                "spent_up_to": True,
                "ended": "capped",
            }
        )
    )
    shown = call(api, idp, "GET", f"/runs/{run_id}").json()["breaker"]
    assert (shown["ended"], shown["spent_usd"], shown["spent_up_to"]) == ("capped", "0.31", True)
    assert [(p["finding"], p["reproduced"]) for p in shown["probes"]] == [
        ("broke", True),
        ("broke", False),
        ("special_cased", None),
        ("nothing_found", None),
    ]
    assert shown["probes"][0] == {
        "finding": "broke",
        "reproduced": True,
        "exit_status": 1,
        "command": "pytest -k edge",
        "detail": "x",
    }
    assert shown["probes"][3]["detail"] == ""


def test_a_run_with_a_budget_and_no_record_has_no_breaker_key(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    with_breaker(bundle)
    run_id = queued(api, idp, bundle, "waiting")
    assert "breaker" not in call(api, idp, "GET", f"/runs/{run_id}").json()


def test_a_run_without_a_budget_has_no_breaker_key_even_with_a_record(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "unbudgeted")
    cloud.records.save_breaker(found_for(run_id, "e" * 40))
    assert "breaker" not in call(api, idp, "GET", f"/runs/{run_id}").json()


def test_a_damaged_record_is_flagged_and_the_detail_is_still_a_200(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    with_breaker(bundle)
    run_id = queued(api, idp, bundle, "damaged")
    cloud.records.client.put_item(  # type: ignore[attr-defined]
        TableName=cloud.records.table_name,  # type: ignore[attr-defined]
        Item={"pk": {"S": f"RUN#{run_id}"}, "sk": {"S": "BREAKER"}, "record": {"S": "{not json"}},
    )
    answer = call(api, idp, "GET", f"/runs/{run_id}")
    assert answer.status_code == 200
    assert answer.json()["breaker"] == {"damaged": True}


def test_text_the_gate_refuses_is_sent_as_null_and_the_rest_is_clipped(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    with_breaker(bundle)
    run_id = queued(api, idp, bundle, "refused")
    long = "word " * 200
    cloud.records.save_breaker(
        BreakerRecord(
            run_id=run_id,
            candidate="e" * 40,
            ended="finished",
            probes=(
                Probe(
                    command="echo Signed-off-by: someone",
                    finding=Finding.SPECIAL_CASED,
                    detail="Generated with a model.",
                ),
                Probe(command="echo ok", finding=Finding.STUB_PASSES, detail=long.strip()[:590]),
            ),
            saved_at=T0,
        )
    )
    first, second = call(api, idp, "GET", f"/runs/{run_id}").json()["breaker"]["probes"]
    assert (first["command"], first["detail"]) == (None, None)
    assert second["command"] == "echo ok"
    assert second["detail"].endswith("...")
    assert len(second["detail"]) <= 303

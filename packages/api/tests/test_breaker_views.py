"""The report an owner reads carries what the breaker tried, and the run detail the dashboard
reads does not change."""

import pytest
from idp_fixture import FakeIdp
from spend_fixture import queued

from api_server import call
from bundle_fixture import Bundle
from records_fixture import T0
from relay_domain.breaker import BreakerRecord, Finding, Probe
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


def test_the_report_in_both_forms_lists_the_probes_and_the_detail_has_none(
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


def test_a_run_whose_breaker_did_not_run_has_a_null_section_and_no_heading(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "plain")
    assert call(api, idp, "GET", f"/runs/{run_id}/report").json()["breaker"] is None
    text = call(api, idp, "GET", f"/runs/{run_id}/report", headers={"Accept": "text/markdown"}).text
    assert "## Breaker" not in text

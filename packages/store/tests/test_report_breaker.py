from datetime import UTC, datetime
from typing import Any

from bundle_fixture import Bundle, built, submit_stored
from relay_domain.breaker import BreakerRecord, Finding, Probe
from relay_domain.events import Actor, ActorKind
from relay_store.local import LocalStore
from relay_store.report import render

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")


def queued(store: LocalStore, bundle: Bundle) -> str:
    return submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run.run_id


def record(run_id: str, *probes: Probe, ended: str = "finished") -> BreakerRecord:
    return BreakerRecord.model_validate(
        {
            "run_id": run_id,
            "candidate": "d" * 40,
            "ended": ended,
            "probes": [probe.model_dump(mode="json") for probe in probes],
            "saved_at": T0,
        }
    )


def test_a_run_whose_breaker_did_not_run_has_no_section(store: LocalStore, bundle: Bundle) -> None:
    report = built(store, queued(store, bundle))
    assert report["breaker"] is None
    assert "## Breaker" not in render(report)


def test_the_report_lists_reproduced_breaks_first_and_labels_the_claims(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = queued(store, bundle)
    claim = Probe(
        command="python -c 'f(3)'", finding=Finding.SPECIAL_CASED, detail="Branches on 3."
    )
    again = Probe(command="pytest -k edge", exit_status=1, finding=Finding.BROKE, reproduced=True)
    store.save_breaker(record(run_id, claim, again))
    report: dict[str, Any] = built(store, run_id)
    text = render(report)
    assert "reported 2 probes. It finished." in text
    broke = text.index("broke (failed again when run a second time, exit 1)")
    cased = text.index("special_cased (claimed, not confirmed): `python -c 'f(3)'`")
    assert broke < cased


def test_a_capped_step_says_its_budget_ran_out(store: LocalStore, bundle: Bundle) -> None:
    run_id = queued(store, bundle)
    store.save_breaker(record(run_id, ended="capped"))
    assert "reported 0 probes. Its budget ran out before it finished." in render(
        built(store, run_id)
    )


def test_a_breaker_record_that_does_not_load_is_reported_as_unavailable(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = queued(store, bundle)
    (store.root / "runs" / run_id / "breaker.json").write_text("{", "utf-8")
    report = built(store, run_id)
    assert report["breaker"]["damaged"] is True
    assert "The breaker's findings are unavailable" in render(report)

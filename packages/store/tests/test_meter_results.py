"""`meter_of` over a fixed set of raw objects, against the results recorded with FORMAT.

A digest stored under one FORMAT is served as long as the version matches, so a change to what
`meter_of`, `fields_of`, `Meter` or `Shown` returns for an object has to raise FORMAT. Record the
new results with RELAY_RECORD_METERS=1 after raising it.
"""

import json
import os
from pathlib import Path
from typing import Any

from relay_store.evidence import PROVISIONAL_DETAIL
from relay_store.evidence_digest import FORMAT
from relay_store.metering import MAX_TEXT, meter_of

RECORD = Path(__file__).parent / "support" / "meter_results.json"
RUN, TASK, ATTEMPT = "run-00000001", "t1", "t1-1"
REQUIRED = {
    "run_id",
    "task_id",
    "attempt_id",
    "number",
    "model",
    "effort",
    "max_output_tokens",
    "max_turns",
    "outcome",
}


def ordinary(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "run_id": RUN,
        "task_id": TASK,
        "attempt_id": ATTEMPT,
        "number": 1,
        "model": "claude-sonnet-5-5",
        "effort": "medium",
        "max_output_tokens": 1000,
        "max_turns": 10,
        "outcome": "candidate",
        "month": "2026-11",
        "turns": 4,
        "requests": 3,
        "input_tokens": 1200,
        "output_tokens": 80,
        "subject_replaced": True,
        "ledger_nanos": 1500,
        "ledger_usd": "0.000001500",
        "held_nanos": 500,
        "held_usd": "0.000000500",
    }
    data.update(changes)
    return data


def without(*names: str) -> dict[str, Any]:
    return {key: value for key, value in ordinary().items() if key not in names}


def objects() -> dict[str, dict[str, Any]]:
    found = {
        "ordinary": ordinary(),
        "provisional": ordinary(detail=PROVISIONAL_DETAIL, ledger_nanos=0, held_nanos=2000),
        "other detail": ordinary(detail="the attempt did not finish"),
        "no figures": without("ledger_nanos", "ledger_usd", "held_nanos", "held_usd"),
        "no held": without("held_nanos", "held_usd"),
        "no ledger": without("ledger_nanos"),
        "no month": ordinary(month=None),
        "refused: no model": without("model"),
        "refused: no outcome": without("outcome"),
        "refused: extra key": ordinary(surprise=1),
        "refused: negative ledger": ordinary(ledger_nanos=-1),
        "refused: float held": ordinary(held_nanos=1.5),
        "bool ledger": ordinary(ledger_nanos=True),
        "bool turns": ordinary(turns=False),
        "string turns": ordinary(turns="4"),
        "negative requests": ordinary(requests=-3),
        "null effort": ordinary(effort=None),
        "numeric model": ordinary(model=7),
        "string subject": ordinary(subject_replaced="yes"),
        "bad cost": ordinary(ledger_usd="1.5"),
        "long cost": ordinary(ledger_usd="1234567890123456.00"),
        "cost at its limit": ordinary(ledger_usd="999999999999999.999999999999"),
        "text at its limit": ordinary(model="m" * MAX_TEXT),
        "text past its limit": ordinary(model="m" * (MAX_TEXT + 1)),
        "month at its limit": ordinary(month="2026-11-30T23:59"),
        "month past its limit": ordinary(month="2026-11-30T23:59:5"),
        "count at its limit": ordinary(turns=2**63 - 1),
        "count past its limit": ordinary(turns=2**63),
        "nanos at its limit": ordinary(ledger_nanos=2**63 - 1),
        "nanos past its limit": ordinary(ledger_nanos=2**63),
        "zero everything": ordinary(ledger_nanos=0, held_nanos=0, turns=0, requests=0),
        "next month": ordinary(month="2026-12"),
        "month before": ordinary(month="2026-10"),
        "only what is required": {
            key: value for key, value in ordinary().items() if key in REQUIRED
        },
        "escalated": ordinary(rung=1),
    }
    assert len(found) == 35
    return found


def results() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, data in objects().items():
        meter = meter_of(data)
        out[name] = None if meter is None else meter.model_dump(mode="json")
        out[f"{name}: counts toward"] = (
            None
            if meter is None
            else {
                f"{month} {'unstamped' if unstamped else 'stamped'}": meter.counts_toward(
                    month, unstamped=unstamped
                )
                for month in ("2026-10", "2026-11")
                for unstamped in (False, True)
            }
        )
    return out


def test_meter_of_gives_the_recorded_results() -> None:
    got = results()
    recorded = json.loads(RECORD.read_text())
    if os.environ.get("RELAY_RECORD_METERS"):
        if recorded["results"] != got and recorded["format"] == FORMAT:
            raise AssertionError("raise FORMAT in evidence_digest.py, then record again")
        RECORD.write_text(json.dumps({"format": FORMAT, "results": got}, indent=1) + "\n")
        return
    assert recorded["format"] == FORMAT, (
        f"FORMAT is {FORMAT} but the results were recorded under {recorded['format']}: "
        "record them again with RELAY_RECORD_METERS=1"
    )
    changed = sorted(name for name in got if got[name] != recorded["results"].get(name))
    assert not changed, (
        f"meter_of gives other results than recorded for {changed}: digests stored under "
        f"FORMAT {FORMAT} would be served with the old meaning. Raise FORMAT in "
        "evidence_digest.py and record the results again with RELAY_RECORD_METERS=1"
    )

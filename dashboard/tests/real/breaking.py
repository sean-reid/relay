"""Runs with a breaker budget: one whose breaker the controller ran, and records the real store keeps."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from seed import Seeder
from slice_support import GOOD, metered

from relay_domain.breaker import BreakerRecord, BreakerReport, Finding, Probe, ReportedProbe
from relay_domain.states import RunState
from relay_store.records import Records

MINUTE = timedelta(minutes=1)
COMMAND = (
    "python -c \"from parser import parse; print(parse('2' * 4000 + 'w' + ' ' + '-' * 300))\" "
    "| grep -v 'weeks' && echo unexpected-output-for-an-input-the-checks-never-use"
)
DETAIL = (
    "Weeks with a leading sign parse as days. The checks only ever pass unsigned input, so "
    "nothing noticed. The same input in the other direction also gives the wrong unit, which "
    "suggests the sign is handled in two places."
)


def budgeted(manifest: dict[str, Any]) -> None:
    manifest["schema_version"] = "1.4"
    manifest["budget"]["breaker_model_usd"] = "1.20"


def probe(finding: Finding, command: str, **fields: Any) -> Probe:
    return Probe(command=command, finding=finding, **fields)


def keep(
    records: Records, run_id: str, ended: str, probes: tuple[Probe, ...], **fields: Any
) -> None:
    candidate = records.candidate(run_id)
    head = candidate.head if candidate is not None else "c" * 40
    saved = records.save_breaker(
        BreakerRecord.model_validate(
            {
                "run_id": run_id,
                "candidate": head,
                "ended": ended,
                "probes": [item.model_dump(mode="json") for item in probes],
                "saved_at": datetime.now(UTC),
                **fields,
            }
        )
    )
    assert saved is True, f"{run_id} already has a record, ended {ended}"


def seed(seeder: Seeder) -> dict[str, str]:
    """Runs with a breaker budget: one carried to a candidate whose breaker the controller ran and
    kept; one with a break that failed again, a break that did not, claims, probes that found
    nothing and text the gate refuses; one that ran out of budget before it reported; one that did
    not finish with a claim; one that has no record; and one whose record is damaged. A record that
    confirms a break is saved directly, since only an isolated runner runs a probe again."""
    now = datetime.now(UTC)
    records = seeder.backend.records
    evidence = seeder.backend.evidence

    reported = GOOD.model_copy(
        update={
            "breaker": BreakerReport(
                probes=(
                    ReportedProbe(
                        command="grep -n weeks parser.py",
                        finding=Finding.SPECIAL_CASED,
                        detail="It branches on the inputs the checks use.",
                    ),
                    ReportedProbe(command="make lint", finding=Finding.NOTHING_FOUND),
                )
            )
        }
    )
    carried = seeder.carried(
        "breaker-carried",
        now - 35 * MINUTE,
        reported,
        edit=budgeted,
        worker=metered(evidence, reported),
    )
    found = seeder.submit("breaker-found", now - 30 * MINUTE, edit=budgeted)
    seeder.move(found, RunState.RUNNING, at=now - 29 * MINUTE)
    keep(
        records,
        found.run_id,
        "finished",
        (
            probe(Finding.NOTHING_FOUND, "make lint"),
            probe(Finding.SPECIAL_CASED, "grep -n weeks parser.py", detail=DETAIL),
            probe(
                Finding.BROKE,
                COMMAND,
                exit_status=1,
                reproduced=True,
                detail="The parser returns days for a signed week count.",
            ),
            probe(
                Finding.BROKE,
                "pytest -k signed",
                exit_status=1,
                reproduced=False,
                detail="It failed once and then passed.",
            ),
            probe(
                Finding.WEAKENED_ASSERTION,
                "sed -n 1,20p tests/test_parse.py",
                detail="Generated with a model, so this text is held back.",
            ),
            probe(Finding.STUB_PASSES, "echo Signed-off-by: someone"),
            probe(Finding.NOTHING_FOUND, "make types"),
        ),
        spent_usd=Decimal("0.4125"),
        spent_up_to=True,
    )
    capped = seeder.submit("breaker-capped", now - 25 * MINUTE, edit=budgeted)
    seeder.move(capped, RunState.RUNNING, at=now - 24 * MINUTE)
    keep(records, capped.run_id, "capped", (), spent_usd=Decimal("1.20"))
    unfinished = seeder.submit("breaker-unfinished", now - 20 * MINUTE, edit=budgeted)
    seeder.move(unfinished, RunState.RUNNING, at=now - 19 * MINUTE)
    keep(
        records,
        unfinished.run_id,
        "unfinished",
        (probe(Finding.STUB_PASSES, "cat parser.py", detail="A stub that returns 7 passes."),),
    )
    waiting = seeder.submit("breaker-waiting", now - 15 * MINUTE, edit=budgeted)
    seeder.move(waiting, RunState.RUNNING, at=now - 14 * MINUTE)
    broken = seeder.submit("breaker-damaged", now - 10 * MINUTE, edit=budgeted)
    seeder.move(broken, RunState.RUNNING, at=now - 9 * MINUTE)
    keep(records, broken.run_id, "finished", ())
    client = records.client  # type: ignore[attr-defined]
    client.put_item(
        TableName=records.table_name,  # type: ignore[attr-defined]
        Item={
            "pk": {"S": f"RUN#{broken.run_id}"},
            "sk": {"S": "BREAKER"},
            "record": {"S": "{broken"},
        },
    )
    return {
        "carried": carried.run_id,
        "found": found.run_id,
        "capped": capped.run_id,
        "unfinished": unfinished.run_id,
        "waiting": waiting.run_id,
        "damaged": broken.run_id,
    }

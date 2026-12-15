"""What the breaker tried against a run's result, as the report shows it."""

from typing import Any

from relay_domain.breaker import BreakerRecord, probe_text
from relay_domain.money import format_usd
from relay_store.errors import DamagedBreakerError
from relay_store.records import Records

UNREADABLE = "the stored breaker record cannot be read"


def view(records: Records, run_id: str) -> dict[str, Any] | None:
    """The run's breaker record as data, None when the step did not run."""
    try:
        held = records.breaker(run_id)
    except DamagedBreakerError:
        return {"damaged": True, "reason_text": UNREADABLE}
    return None if held is None else held.model_dump(mode="json")


def lines(found: dict[str, Any] | None) -> list[str]:
    if found is None:
        return []
    head = ["## Breaker", ""]
    if found.get("damaged"):
        return [*head, f"The breaker's findings are unavailable: {found['reason_text']}.", ""]
    record = BreakerRecord.model_validate(found)
    ended = {
        "finished": "It finished.",
        "capped": "Its budget ran out before it finished.",
        "unfinished": "It did not finish.",
    }[record.ended]
    cost = f" It cost ${format_usd(record.spent_usd)}." if record.spent_usd else ""
    tried = f"{len(record.probes)} probe{'' if len(record.probes) == 1 else 's'}"
    ordered = [*record.reproduced, *(p for p in record.probes if p not in record.reproduced)]
    return [
        *head,
        f"A model tried to break the candidate `{record.candidate}` and reported {tried}. {ended}{cost}",
        "",
        *(f"- {probe_text(probe)}" for probe in ordered),
        *([""] if ordered else []),
    ]

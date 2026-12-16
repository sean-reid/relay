"""What the breaker found, as the run page shows it."""

from typing import Any

from relay_api.deps import Services
from relay_domain.breaker import Finding, Probe, shown_command, shown_detail
from relay_domain.money import format_usd
from relay_store.errors import DamagedBreakerError


def _probe(probe: Probe) -> dict[str, Any]:
    return {
        "finding": probe.finding.value,
        "reproduced": probe.reproduced,
        "exit_status": probe.exit_status,
        "command": shown_command(probe),
        "detail": shown_detail(probe),
    }


def breaker_view(stores: Services, data: dict[str, Any]) -> dict[str, Any] | None:
    """The run's breaker record, read only when the run has a breaker budget: None when it has
    no record, `damaged` when the record cannot be read, else how the step ended, what it cost
    and its probes, the breaks that failed again first and the probes that found nothing last.
    A store that cannot answer raises."""
    if data["run"].get("breaker_model_usd") is None:
        return None
    try:
        record = stores.records.breaker(data["run"]["run_id"])
    except DamagedBreakerError:
        return {"damaged": True}
    if record is None:
        return None
    nothing = tuple(p for p in record.probes if p.finding is Finding.NOTHING_FOUND)
    return {
        "ended": record.ended,
        "spent_usd": format_usd(record.spent_usd) if record.spent_usd else None,
        "spent_up_to": record.spent_up_to,
        "probes": [_probe(p) for p in (*record.reproduced, *record.claims, *nothing)],
    }

"""The routing advice of a run as the report shows it."""

from collections.abc import Callable
from typing import Any

from relay_domain.advice import REASON_TEXT
from relay_domain.money import format_usd, from_nanos
from relay_store.errors import DamagedAdviceError
from relay_store.records import Records

UNREADABLE = "the stored advice cannot be read"


def view(records: Records, run_id: str) -> dict[str, Any] | None:
    """The run's advice as data with a sentence for its reason, None when none was recorded."""
    try:
        held = records.advice(run_id)
    except DamagedAdviceError:
        return {"damaged": True, "reason_text": UNREADABLE}
    if held is None:
        return None
    text = None if held.reason is None else REASON_TEXT[held.reason]
    return {**held.model_dump(mode="json"), "reason_text": text}


def lines(advice: dict[str, Any] | None, stamp: Callable[[str], str]) -> list[str]:
    head = ["## Routing advice", ""]
    if advice is None:
        return [*head, "No advice was asked for this run.", ""]
    if advice.get("damaged"):
        return [*head, f"The advice is unavailable: {advice['reason_text']}.", ""]
    asked = f"Asked {stamp(advice['asked_at'])} under wording version {advice['wording_version']}"
    notes = _notes(advice)
    if advice["reason"] is not None:
        return [*head, f"{asked}: {advice['reason_text']}.", "", *notes]
    usage = advice["usage"]
    cost = format_usd(from_nanos(usage["cost_nanos"]))
    return [
        *head,
        f"{asked}, answered by {advice['model']}: {usage['input_tokens']} input and "
        f"{usage['output_tokens']} output tokens, ${cost}, {usage['latency_seconds']:.2f} s, "
        f"{usage['attempts']} attempts.",
        "",
        "| Task | Tier | Chance of an accepted result |",
        "| --- | --- | --- |",
        *(
            f"| {item['task_id']} | {item['policy']} | {item['probability']:.2f} |"
            for item in advice["estimates"]
        ),
        "",
        *notes,
    ]


def _notes(advice: dict[str, Any]) -> list[str]:
    found = []
    if advice["brief_cut"]:
        found.append("The brief was cut before it was sent.")
    if advice["unasked"]:
        listed = ", ".join(f"{item['task_id']} ({item['why']})" for item in advice["unasked"])
        found.append(f"No question was asked about: {listed}.")
    return [*found, ""] if found else []

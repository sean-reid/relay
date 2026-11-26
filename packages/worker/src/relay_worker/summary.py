"""One line per attempt, from the evidence files and the attempt records."""

from pathlib import Path

from pydantic import ValidationError

from relay_domain.loading import load_json
from relay_domain.states import AttemptState
from relay_store.local import LocalStore
from relay_worker.models import Evidence

MAX_EVIDENCE_BYTES = 1 << 20


def _evidence(directory: Path) -> dict[tuple[str, str], Evidence]:
    found: dict[tuple[str, str], Evidence] = {}
    for path in sorted(directory.rglob("*.json")):
        try:
            if path.stat().st_size > MAX_EVIDENCE_BYTES:
                continue
            item = Evidence.model_validate(load_json(path.read_text("utf-8")))
        except (OSError, ValueError, RecursionError, ValidationError):
            continue
        found[item.task_id, item.attempt_id] = item
    return found


def attempt_lines(store: LocalStore, run_id: str) -> list[str]:
    evidence = _evidence(store.run_directory(run_id) / "evidence")
    lines: list[str] = []
    for task in store.tasks(run_id):
        for attempt in store.attempts(run_id, task.task_id):
            item = evidence.get((attempt.task_id, attempt.attempt_id))
            if item is None:
                continue
            verdict = (
                "accepted"
                if attempt.state is AttemptState.ACCEPTED
                else f"{attempt.state.value}: {' '.join(attempt.detail.split())}"
            )
            turns = "-" if item.turns is None else item.turns
            lines.append(
                f"{attempt.task_id}  attempt {attempt.number}  {item.model}  {item.effort}"
                f"  {item.outcome}  turns {turns}  requests {item.requests}"
                f"  tokens {item.input_tokens} in {item.output_tokens} out"
                f"  ${item.ledger_usd}  {verdict}"
            )
    return lines

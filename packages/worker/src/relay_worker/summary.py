"""One line per attempt, from the evidence files and the attempt records."""

from pathlib import Path

from pydantic import ValidationError

from relay_domain.states import AttemptState
from relay_store.evidence import read_evidence
from relay_store.records import Records
from relay_store.scratch import Scratch
from relay_worker.models import Evidence
from relay_worker.sdk_worker import clean_text


def _evidence(directory: Path) -> dict[tuple[str, str], Evidence]:
    found: dict[tuple[str, str], Evidence] = {}
    for _, data in read_evidence(directory):
        try:
            item = Evidence.model_validate(data)
        except ValidationError:
            continue
        found[item.task_id, item.attempt_id] = item
    return found


def _shown(value: object) -> str:
    return clean_text(value) or ""


def attempt_lines(records: Records, scratch: Scratch, run_id: str) -> list[str]:
    evidence = _evidence(scratch.run_directory(run_id) / "evidence")
    lines: list[str] = []
    for task in records.tasks(run_id):
        for attempt in records.attempts(run_id, task.task_id):
            item = evidence.get((attempt.task_id, attempt.attempt_id))
            if item is None:
                continue
            verdict = (
                "accepted"
                if attempt.state is AttemptState.ACCEPTED
                else f"{attempt.state.value}: {_shown(' '.join(attempt.detail.split()))}"
            )
            turns = "-" if item.turns is None else item.turns
            lines.append(
                f"{_shown(attempt.task_id)}  attempt {attempt.number}  {_shown(item.model)}"
                f"  {_shown(item.effort)}  {_shown(item.outcome)}  turns {turns}"
                f"  requests {item.requests}"
                f"  tokens {item.input_tokens} in {item.output_tokens} out"
                f"  ${_shown(item.ledger_usd)}  {verdict}"
            )
    return lines

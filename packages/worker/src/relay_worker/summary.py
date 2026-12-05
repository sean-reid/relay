"""One line per attempt, from the store's evidence and the attempt records."""

from pydantic import ValidationError

from relay_domain.states import AttemptState
from relay_store.evidence import EvidenceStore, reading
from relay_store.records import Records
from relay_worker.agent_files import clean_text
from relay_worker.models import Evidence


def _evidence(store: EvidenceStore, run_id: str) -> dict[tuple[str, str], Evidence]:
    found: dict[tuple[str, str], Evidence] = {}
    with reading(store.read_all(run_id)) as entries:
        for entry in entries:
            data = entry.data
            try:
                item = Evidence.model_validate(data)
            except ValidationError:
                continue
            found[item.task_id, item.attempt_id] = item
    return found


def _shown(value: object) -> str:
    return clean_text(value) or ""


def attempt_lines(records: Records, evidence: EvidenceStore, run_id: str) -> list[str]:
    held = _evidence(evidence, run_id)
    lines: list[str] = []
    for task in records.tasks(run_id):
        for attempt in records.attempts(run_id, task.task_id):
            item = held.get((attempt.task_id, attempt.attempt_id))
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

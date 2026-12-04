"""Evidence files left in a store, and months no other test has used."""

import itertools
from pathlib import Path

from relay_store.evidence import evidence_name
from relay_store.local import LocalStore
from relay_worker.models import Evidence

_MONTHS = itertools.count()


def leave(
    store: LocalStore,
    owner: str,
    task: str,
    attempt: int,
    *,
    settled: int,
    month: str | None,
    held: int = 0,
    rung: int = 0,
) -> Path:
    """Write an evidence file the way a worker does, under a run directory of the store."""
    directory = store.root / "runs" / owner / "evidence" / evidence_name(owner)
    directory.mkdir(parents=True, exist_ok=True)
    evidence = Evidence(
        run_id=owner,
        task_id=task,
        attempt_id=f"{task}-{attempt}",
        number=attempt,
        model="claude-sonnet-5-5",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        outcome="candidate",
        month=month,
        rung=rung,
        ledger_nanos=settled,
        held_nanos=held,
    )
    path = directory / f"{evidence_name(f'{task}-{attempt}')}.json"
    path.write_text(evidence.model_dump_json())
    return path


def fresh_month() -> str:
    """A month no other test in this process has used."""
    n = next(_MONTHS)
    return f"{2040 + n // 12}-{n % 12 + 1:02d}"

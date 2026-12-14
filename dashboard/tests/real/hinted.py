"""The hints scenario: a run whose api task asked a question after taking the owner's first hint."""

from datetime import UTC, datetime, timedelta
from typing import Any

from asking import WORKER_ASKS
from seed import OWNER, Seeder
from slice_support import GOOD

from relay_controller.scripted import Script
from relay_store import hinting

MINUTE = timedelta(minutes=1)
FIRST = "the bug is in the lexer, not the parser"
SECOND = "the lemma you need is in Mathlib as Nat.add_comm"


def seed(seeder: Seeder, name: str) -> dict[str, Any]:
    """Two hints on the api task: the first reached the attempt that asked, the second waits.

    The first is given before the controller works the run, so the delivery is the controller's,
    not a record written to look delivered.
    """
    if name != "hints":
        return {}
    now = datetime.now(UTC)
    records, inputs = seeder.backend.records, seeder.backend.inputs
    run = seeder.submit("task-hints", now - 20 * MINUTE)
    hinting.give(records, inputs, run.run_id, "api", FIRST, OWNER, now - 19 * MINUTE)
    seeder.scripts[run.run_id] = Script(
        tasks={**GOOD.tasks, "api": (WORKER_ASKS, *GOOD.tasks["api"])}
    )
    state = seeder.work(run.run_id)
    assert state == "needs_input", state
    hinting.give(records, inputs, run.run_id, "api", SECOND, OWNER, now - 2 * MINUTE)
    return {"hints": run.run_id}

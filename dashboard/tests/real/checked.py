"""A run whose one attempt a real carry rejected, with what each check wrote kept by the carry."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from seed import Seeder
from slice_support import GOOD, SLICE

from relay_controller.scripted import Script, Step
from relay_domain.states import RunState

REPORT = (
    'i=1; while [ $i -le 260 ]; do echo "line $i: walking the graph"; i=$((i + 1)); done; '
    "printf 'expected <b>reach</b> in src/api.txt '; printf '%0300d\\n' 0; exit 1"
)


def seed(seeder: Seeder, name: str) -> dict[str, str]:
    if name != "check-output":
        return {}
    acceptance = json.loads((SLICE / "acceptance.json").read_text())
    acceptance["checks"].append(
        {**acceptance["checks"][0], "id": "api-report", "argv": ["sh", "-c", REPORT]}
    )

    def report_too(run: dict[str, Any]) -> None:
        run["tasks"][0]["acceptance_checks"].append("api-report")

    wrong = Step(write={"src/api.txt": "nothing to see\n"}, summary="first try")
    run = seeder.carried(
        "graph-walk",
        datetime.now(UTC) - timedelta(minutes=1),
        Script(tasks={**GOOD.tasks, "api": (wrong,)}),
        attempts=1,
        acceptance=acceptance,
        edit=report_too,
    )
    assert run.state is RunState.INCOMPLETE, run.state
    return {"checked": run.run_id}

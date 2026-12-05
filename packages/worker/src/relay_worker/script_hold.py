"""Keeping a scripted worker to the runs its script was written for."""

from collections.abc import Callable
from datetime import UTC, datetime

from relay_controller.holds import Hold
from relay_controller.scripted import Script
from relay_domain.runs import RunRecord
from relay_store.evidence import EvidenceStore, reading
from relay_store.inputs import Inputs
from relay_worker.scripted_attempts import SCRIPTED

NOT_COVERED = (
    "the script has no steps for some task of this run, so the scripted loop leaves it alone"
)
WORKED_BY_MODEL = "a model already worked this run, so the scripted loop leaves it alone"
FOREVER = datetime(9999, 1, 1, tzinfo=UTC)


def script_problem(
    inputs: Inputs, evidence: EvidenceStore, run: RunRecord, script: Script
) -> str | None:
    """Why `script` must not work `run`, or None: a task id the script lacks, or an attempt
    whose evidence does not say the scripted worker made it."""
    manifest = inputs.manifest(run.input_revision)
    if any(task.id not in script.tasks for task in manifest.tasks):
        return NOT_COVERED
    with reading(evidence.read_all(run.run_id)) as items:
        for found in items:
            if found.data is None or found.data.get("model") != SCRIPTED:
                return WORKED_BY_MODEL
    return None


class ScriptHold:
    """Holds every run `script` was not written for, without a wake time, and says why once."""

    def __init__(
        self,
        inputs: Inputs,
        evidence: EvidenceStore,
        script: Script,
        say: Callable[[str], None],
    ) -> None:
        self._inputs = inputs
        self._evidence = evidence
        self._script = script
        self._say = say
        self._told: set[str] = set()

    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        problem = script_problem(self._inputs, self._evidence, run, self._script)
        if problem is None:
            return None
        if run.run_id not in self._told:
            self._told.add(run.run_id)
            self._say(f"loop: {run.run_id}: {problem}")
        return Hold(problem, FOREVER)

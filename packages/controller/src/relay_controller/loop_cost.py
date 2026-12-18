"""What a run's step weighs, from the environments its tasks and checks name."""

from relay_controller.admission import UNKNOWN, Cost, cost_of_environments
from relay_controller.environments import names_in
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.loading import load_json
from relay_domain.runs import RunRecord
from relay_store.inputs import Inputs


class StepCosts:
    """The weight of a step of each input revision, read once from the manifest and its checks.

    A step counts the widest environment the run names, since its checks run in the same
    environments as its attempt. A revision that cannot be read makes its step run alone, so its
    carry reports what is wrong with it, and is read again at the next step.
    """

    def __init__(self, inputs: Inputs) -> None:
        self._inputs = inputs
        self._seen: dict[str, Cost] = {}

    def of(self, run: RunRecord) -> Cost:
        if run.input_revision not in self._seen:
            found = self._read(run.input_revision)
            if found is None:
                return UNKNOWN
            self._seen[run.input_revision] = found
        return self._seen[run.input_revision]

    def _read(self, revision: str) -> Cost | None:
        try:
            manifest = self._inputs.manifest(revision)
            path = self._inputs.input_file(revision, manifest.acceptance.checks_manifest)
            acceptance = AcceptanceManifest.model_validate(load_json(path.read_text("utf-8")))
            return cost_of_environments(map(str, names_in(manifest, acceptance)))
        except Exception:
            return None

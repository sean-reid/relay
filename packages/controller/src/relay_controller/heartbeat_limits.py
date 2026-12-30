"""How long each step of the loop may take before it must be presumed hung."""

from relay_controller.deps import ECOSYSTEMS
from relay_controller.deps_build import (
    EXPORT_SECONDS,
    FETCH_SECONDS,
    INSTALL_SECONDS,
    PROBE_SECONDS,
)
from relay_controller.deps_cache import BUILD_WAIT_SECONDS
from relay_controller.dockerio import BUILD_TIMEOUT_SECONDS
from relay_controller.environments import ENVIRONMENTS, names_in
from relay_controller.evidence import runs
from relay_controller.lean_cache import AUDIT_SECONDS, WARM_SECONDS
from relay_domain.acceptance import LEAN_ADAPTERS, AcceptanceManifest
from relay_domain.loading import load_json
from relay_domain.manifest import RunManifest
from relay_domain.runs import RunRecord
from relay_store.inputs import Inputs

HOUR = 3600.0
CONTROL_LIMIT = 15 * 60.0
REQUEST_LIMIT = 15 * 60.0
PUBLISH_LIMIT = 30 * 60.0
BETWEEN_LIMIT = 10 * 60.0
# a hung start-up phase is beaten for this long, so the not-beating alert follows it by up to 40 minutes
START_LIMIT = 30 * 60.0
QUICK_START_LIMIT = 10 * 60.0
IDLE_MARGIN = 10 * 60.0
HOLD_MARGIN = 30 * 60.0
CARRY_FLOOR = HOUR
UNREAD_VERIFICATION = 3 * HOUR
UNREAD_ATTEMPT = 24 * HOUR
MAX_LIMIT = 48 * HOUR

HOLD_LIMIT = (
    max(
        [float(BUILD_TIMEOUT_SECONDS), *(float(env.build_seconds) for env in ENVIRONMENTS.values())]
    )
    + HOLD_MARGIN
)


def verification_seconds(manifest: RunManifest, acceptance: AcceptanceManifest) -> float:
    """The longest the checks after an attempt can take.

    A task's checks run after its attempt and, once every task is accepted, the combined check
    runs all of them again, so the bound is twice the sum of the checks' own time limits, each
    counted for every run it may get. An environment the carry has not built yet adds its image
    build time.
    """
    checks = 2.0 * sum(check.timeout_seconds * runs(check) for check in acceptance.checks)
    builds = max(
        (
            float(ENVIRONMENTS[name].build_seconds)
            for name in map(str, names_in(manifest, acceptance))
            if name in ENVIRONMENTS
        ),
        default=0.0,
    )
    return checks + builds


def install_seconds(manifest: RunManifest, acceptance: AcceptanceManifest) -> float:
    """The longest the dependencies of a run can take to install in one carry. They are installed
    one ecosystem after another, so each ecosystem the run's environments name counts: each step
    of a build, and a wait for another builder of the same install."""
    names = set(map(str, names_in(manifest, acceptance)))
    ecosystems = sum(1 for eco in ECOSYSTEMS if eco.environments & names)
    steps = EXPORT_SECONDS + FETCH_SECONDS + PROBE_SECONDS + INSTALL_SECONDS
    return float(ecosystems * (steps + BUILD_WAIT_SECONDS))


def lean_cache_seconds(acceptance: AcceptanceManifest) -> float:
    """The longest one carry may spend filling and auditing the compiled-module cache."""
    proves = any(check.adapter in LEAN_ADAPTERS for check in acceptance.checks)
    return float(WARM_SECONDS + AUDIT_SECONDS) if proves else 0.0


def carry_seconds(manifest: RunManifest, acceptance: AcceptanceManifest) -> float:
    """The run's attempt hours plus its verification, which is at least an hour, plus the time
    its dependencies can take to install and its proofs' module cache to fill."""
    attempt = manifest.execution.max_attempt_hours * HOUR
    checks = max(verification_seconds(manifest, acceptance), CARRY_FLOOR)
    extra = install_seconds(manifest, acceptance) + lean_cache_seconds(acceptance)
    return min(attempt + checks + extra, MAX_LIMIT)


class CarryLimits:
    """The carry limit of each input revision, read once from the manifest and its checks."""

    def __init__(self, inputs: Inputs) -> None:
        self._inputs = inputs
        self._seen: dict[str, float] = {}

    def of(self, run: RunRecord) -> float:
        """A revision that cannot be read gets the longest attempt and three hours of checks."""
        if run.input_revision not in self._seen:
            self._seen[run.input_revision] = self._read(run.input_revision)
        return self._seen[run.input_revision]

    def _read(self, revision: str) -> float:
        try:
            manifest = self._inputs.manifest(revision)
        except Exception:
            return UNREAD_ATTEMPT + UNREAD_VERIFICATION
        try:
            path = self._inputs.input_file(revision, manifest.acceptance.checks_manifest)
            acceptance = AcceptanceManifest.model_validate(load_json(path.read_text("utf-8")))
        except Exception:
            attempt = manifest.execution.max_attempt_hours * HOUR
            return min(attempt + UNREAD_VERIFICATION, MAX_LIMIT)
        return carry_seconds(manifest, acceptance)

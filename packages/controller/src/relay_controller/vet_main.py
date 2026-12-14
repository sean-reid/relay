"""`relay-controller vet DIR`: trace each requirement of a handoff to the checks that cover it,
and evaluate each proof statement on the instances its task lists."""

import argparse
import sys
import tempfile
from pathlib import Path

from relay_controller.check_result import sandbox_failed_line
from relay_controller.container import SandboxError
from relay_controller.dockerio import available
from relay_controller.environments import UnknownEnvironmentError, container_sandboxes
from relay_controller.lean_eval import Evaluation, evaluate
from relay_controller.lean_steps import Ended, Plan, Step
from relay_controller.prove_handoff import NotReadyError, load_handoff
from relay_controller.sandbox_labels import sandbox_labels
from relay_controller.vet_lean import Run, statements
from relay_domain.vetting import NOT_LISTED, VETTING_FILE, VETTING_MAX_BYTES, flags, vet
from relay_store.attachment import write_attachment

NOT_READY = 2
BROKE = 3


def add_vet_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("directory", type=Path, help="a handoff directory that prepare made ready")


def _evaluator(scratch: Path) -> Run | None:
    """The way to evaluate a statement in the Lean image, or None when Docker does not answer."""
    if not available():
        return None
    sandboxes = container_sandboxes(sandbox_labels(scratch))

    def run(plan: Plan, text: str) -> Evaluation:
        try:
            return evaluate(sandboxes.get(plan.environment), plan, text)
        except (SandboxError, UnknownEnvironmentError, ValueError, OSError) as error:
            return Evaluation(Step(Ended.BROKEN, None, sandbox_failed_line(error)), "")

    return run


def vet_command(args: argparse.Namespace) -> int:
    try:
        handoff = load_handoff(args.directory, (VETTING_FILE,))
    except NotReadyError as error:
        print(f"not a ready handoff: {error}", file=sys.stderr)
        return NOT_READY
    with tempfile.TemporaryDirectory(prefix="relay-vet-") as scratch:
        listed = any(check.instances for check in handoff.acceptance.checks)
        run = _evaluator(Path(scratch)) if listed else None
        kept = statements(handoff, run)
    record = vet(handoff.manifest, handoff.acceptance, handoff.acceptance_sha256, kept)
    data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > VETTING_MAX_BYTES:
        print(
            f"the trace is {len(data)} bytes, over the {VETTING_MAX_BYTES} byte limit",
            file=sys.stderr,
        )
        return BROKE
    try:
        path = write_attachment(handoff.directory, VETTING_FILE, data)
    except OSError as error:
        print(f"could not write the trace: {error}", file=sys.stderr)
        return BROKE
    for item in record.statements:
        if item.evaluated:
            tally = ", ".join(
                f"{sum(i.result == word for i in item.instances)} {word}"
                for word in ("true", "false", "undecidable", "error")
            )
            print(f"task {item.task}: {len(item.instances)} instances evaluated: {tally}")
    if not record.requirements_listed:
        print(f"{NOT_LISTED}: spec.yaml has no requirements, so there is nothing to trace")
    for line in flags(record):
        print(line)
    print(
        f"wrote {path}; run agentctl prepare {handoff.directory} --repo REPO again so the bundle lists it"
    )
    return 0

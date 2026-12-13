"""One container that compiles a trusted statement with `#eval` lines appended, in the image the
Lean checks run in, with no network and the limits of the verify step."""

import tempfile
from pathlib import Path
from typing import NamedTuple

from relay_controller.container import DockerSandbox
from relay_controller.lean_container import DRIVER, ENVIRONMENT, ended, trusted_inputs
from relay_controller.lean_digest import TRUSTED
from relay_controller.lean_steps import Plan, Step

EVAL_OUTPUT = "eval.txt"
MAX_OUTPUT_BYTES = 256 * 1024


class Evaluation(NamedTuple):
    """How the container ended, and what the compiler and the evaluations printed."""

    step: Step
    output: str


def evaluate(sandbox: DockerSandbox, plan: Plan, text: str) -> Evaluation:
    """Compile `text`, the trusted file with its `#eval` lines, after the trusted copies of the
    project modules `plan` names. The compiler's own errors are results, so only a container
    that did not finish ends the evaluation without output."""
    seconds = plan.verify_seconds
    with tempfile.TemporaryDirectory(prefix="relay-eval-") as scratch:
        root = Path(scratch)
        statement = root / TRUSTED
        statement.write_text(text, encoding="utf-8")
        work, out, log = root / "work", root / "out", root / "eval.log"
        work.mkdir()
        out.mkdir()
        log.touch()
        finished = sandbox.run_finished(
            [*DRIVER, "eval", str(seconds)],
            work,
            env=ENVIRONMENT,
            files={TRUSTED: statement, **trusted_inputs(plan, root)},
            out=out,
            gateway_port=None,
            timeout_seconds=seconds,
            log=log,
        )
        step = ended(finished, seconds, "evaluation")
        written = out / EVAL_OUTPUT
        output = ""
        if written.is_file() and not written.is_symlink():
            with written.open("rb") as handle:
                output = handle.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
        return Evaluation(step, output)

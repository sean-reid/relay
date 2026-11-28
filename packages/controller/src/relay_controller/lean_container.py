"""The two containers a proof goes through: build the candidate's file, then verify its module."""

import contextlib
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from relay_controller.container import DockerSandbox, RefusedError, SandboxError
from relay_controller.lean_steps import Ended, Plan, Step, parse_verdict, results
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome

DRIVER = ["python3", "-I", "/opt/relay-lean/driver.py"]
ENVIRONMENT = {"LANG": "C.UTF-8"}
MODULE = "Cand/Proof.olean"
MAX_MODULE_BYTES = 256 << 20
MAX_VERDICT_BYTES = 4096
KILLED = 137

Result = tuple[CheckOutcome, int | None, str]


def _regular(root: Path, relative: str, limit: int) -> Path | None:
    """The file at `relative` under `root` if it is a regular file, never through a link."""
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            return None
    return path if path.is_file() and path.stat().st_size <= limit else None


def _ended(status: int | None, seconds: int) -> Step:
    if status is None:
        return Step(Ended.TIMED_OUT, None, f"timed out after {seconds} seconds")
    if status == 0:
        return Step(Ended.PASSED, 0)
    if status == KILLED:
        return Step(Ended.OUT_OF_MEMORY, status, "killed by the memory limit")
    return Step(Ended.FAILED, status)


class LeanContainers:
    def __init__(self, sandbox: DockerSandbox) -> None:
        self._sandbox = sandbox

    def run(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
    ) -> dict[str, Result]:
        """Build once, verify once on that build's module, and give each check its own result."""
        with tempfile.TemporaryDirectory(prefix="relay-lean-") as scratch:
            root = Path(scratch)
            build_log, verify_log = root / "build.log", root / "verify.log"
            build_log.touch()
            verify_log.touch()
            (root / "empty").mkdir()
            verify: Step | None = None
            verdict: dict[str, str] | None = None
            module, build = self._build(plan, tree, root, build_log)
            if module is not None:
                verify, verdict = self._verify(plan, module, trusted, root, verify_log)
            found = results(definitions, build, build_log.read_bytes()[: 1 << 20], verify, verdict)
            for item in definitions:
                building = item.adapter is CheckAdapter.LEAN_BUILD
                shutil.copyfile(build_log if building else verify_log, logs[item.id])
            return found

    def _build(self, plan: Plan, tree: Path, root: Path, log: Path) -> tuple[Path | None, Step]:
        proof = _regular(tree, plan.proof_file, 1 << 20)
        if proof is None:
            return None, Step(Ended.FAILED, None, "the proof file is missing")
        out, empty = root / "build-out", root / "empty"
        out.mkdir()
        try:
            status = self._sandbox.run(
                [*DRIVER, "build"],
                empty,
                env=ENVIRONMENT,
                files={"Proof.lean": proof},
                out=out,
                gateway_port=None,
                timeout_seconds=plan.build_seconds,
                log=log,
            )
        except RefusedError:
            return None, Step(Ended.FAILED, None, "the build left output that is not accepted")
        except SandboxError as error:
            return None, Step(Ended.BROKEN, None, f"the sandbox failed: {error}")
        step = _ended(status, plan.build_seconds)
        built = _regular(out, MODULE, MAX_MODULE_BYTES)
        if step.ended is Ended.PASSED and built is None:
            return None, Step(Ended.FAILED, 0, "the build produced no module")
        if step.ended is not Ended.PASSED or built is None:
            return None, step
        kept = root / "Proof.olean"
        shutil.copyfile(built, kept)
        return kept, step

    def _verify(
        self, plan: Plan, module: Path, trusted: Path, root: Path, log: Path
    ) -> tuple[Step, dict[str, str] | None]:
        out, empty = root / "verify-out", root / "empty"
        out.mkdir()
        try:
            status = self._sandbox.run(
                [*DRIVER, "verify", *plan.allowed_axioms],
                empty,
                env=ENVIRONMENT,
                files={"Proof.olean": module, "Trusted.lean": trusted},
                out=out,
                gateway_port=None,
                timeout_seconds=plan.verify_seconds,
                log=log,
            )
        except SandboxError as error:
            return Step(Ended.BROKEN, None, f"the sandbox failed: {error}"), None
        except RefusedError:
            return Step(Ended.FAILED, None), None
        step = _ended(status, plan.verify_seconds)
        if status == KILLED:
            return step, None
        if status == 3:
            return Step(Ended.BROKEN, status, "the trusted file does not compile"), None
        written = _regular(out, "verdict.txt", MAX_VERDICT_BYTES)
        if status != 0 or written is None:
            return step, None
        with contextlib.suppress(UnicodeDecodeError):
            return step, parse_verdict(written.read_text(encoding="utf-8"))
        return step, None

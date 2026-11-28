"""The two containers a proof goes through: build and export the candidate's file, then verify
the export. No compiled module of the candidate ever reaches the second container."""

import contextlib
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from relay_controller.container import DockerSandbox, RefusedError, SandboxError
from relay_controller.container_start import Finished
from relay_controller.lean_steps import Ended, Plan, Step, parse_verdict, results
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome

DRIVER = ["python3", "-I", "/opt/relay-lean/driver.py"]
ENVIRONMENT = {"LANG": "C.UTF-8"}
EXPORT = "proof.export"
MAX_PROOF_BYTES = 1 << 20
MAX_EXPORT_BYTES = 1 << 30
MAX_VERDICT_BYTES = 4096
TRUSTED_PROBLEM = 3
EXPORT_FAILED = 5

Result = tuple[CheckOutcome, int | None, str]


def _regular(root: Path, relative: str) -> Path | None:
    """The file at `relative` under `root`, if it is a regular file reached through no link."""
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            return None
    return path if path.is_file() else None


def _ended(finished: Finished, seconds: int) -> Step:
    if finished.status is None:
        return Step(Ended.TIMED_OUT, None, f"timed out after {seconds} seconds")
    if finished.oom_killed:
        return Step(Ended.OUT_OF_MEMORY, finished.status, "killed by the memory limit")
    if finished.status == 0:
        return Step(Ended.PASSED, 0)
    return Step(Ended.FAILED, finished.status)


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
        """Build once, verify once on that build's export, and give each check its own result."""
        with tempfile.TemporaryDirectory(prefix="relay-lean-") as scratch:
            root = Path(scratch)
            build_log, verify_log = root / "build.log", root / "verify.log"
            build_log.touch()
            verify_log.touch()
            verify: Step | None = None
            verdict: dict[str, str] | None = None
            export, build = self._build(plan, tree, trusted, root, build_log)
            if export is not None:
                verify, verdict = self._verify(plan, export, trusted, root, verify_log)
            found = results(
                definitions,
                build,
                build_log.read_bytes()[: 1 << 20],
                export is not None,
                verify,
                verdict,
            )
            for item in definitions:
                building = item.adapter is CheckAdapter.LEAN_BUILD
                shutil.copyfile(build_log if building else verify_log, logs[item.id])
            return found

    def _step(
        self,
        argv: list[str],
        root: Path,
        name: str,
        files: Mapping[str, Path],
        seconds: int,
        log: Path,
    ) -> tuple[Finished, Path]:
        """One container on a scratch directory made for it alone and thrown away after."""
        work, out = root / f"{name}-work", root / f"{name}-out"
        work.mkdir()
        out.mkdir()
        finished = self._sandbox.run_finished(
            argv,
            work,
            env=ENVIRONMENT,
            files=files,
            out=out,
            gateway_port=None,
            timeout_seconds=seconds,
            log=log,
        )
        shutil.rmtree(work, ignore_errors=True)
        return finished, out

    def _build(
        self, plan: Plan, tree: Path, trusted: Path, root: Path, log: Path
    ) -> tuple[Path | None, Step]:
        proof = _regular(tree, plan.proof_file)
        if proof is None:
            return None, Step(Ended.FAILED, None, "the proof file is missing")
        if proof.stat().st_size > MAX_PROOF_BYTES:
            return None, Step(Ended.FAILED, None, "the proof file is too large")
        try:
            finished, out = self._step(
                [*DRIVER, "build"],
                root,
                "build",
                {"Proof.lean": proof, "Trusted.lean": trusted},
                plan.build_seconds,
                log,
            )
        except RefusedError:
            return None, Step(Ended.FAILED, None, "the build left output that is not accepted")
        except SandboxError as error:
            return None, Step(Ended.BROKEN, None, f"the sandbox failed: {error}")
        step = _ended(finished, plan.build_seconds)
        if finished.status == TRUSTED_PROBLEM and not finished.oom_killed:
            return None, Step(Ended.BROKEN, TRUSTED_PROBLEM, "the trusted file is not usable")
        if finished.status == EXPORT_FAILED and not finished.oom_killed:
            return None, Step(Ended.PASSED, EXPORT_FAILED)
        built = _regular(out, EXPORT)
        if step.ended is not Ended.PASSED:
            return None, step
        if built is None or built.stat().st_size > MAX_EXPORT_BYTES:
            return None, Step(Ended.PASSED, EXPORT_FAILED)
        kept = root / EXPORT
        shutil.copyfile(built, kept)
        return kept, step

    def _verify(
        self, plan: Plan, export: Path, trusted: Path, root: Path, log: Path
    ) -> tuple[Step, dict[str, str] | None]:
        try:
            finished, out = self._step(
                [*DRIVER, "verify", *plan.allowed_axioms],
                root,
                "verify",
                {EXPORT: export, "Trusted.lean": trusted},
                plan.verify_seconds,
                log,
            )
        except SandboxError as error:
            return Step(Ended.BROKEN, None, f"the sandbox failed: {error}"), None
        except RefusedError:
            return Step(Ended.FAILED, None), None
        step = _ended(finished, plan.verify_seconds)
        if finished.status == TRUSTED_PROBLEM and not finished.oom_killed:
            return Step(Ended.BROKEN, TRUSTED_PROBLEM, "the trusted file is not usable"), None
        written = _regular(out, "verdict.txt")
        if step.ended is not Ended.PASSED or written is None:
            return step, None
        if written.stat().st_size > MAX_VERDICT_BYTES:
            return step, None
        with contextlib.suppress(UnicodeDecodeError):
            return step, parse_verdict(written.read_text(encoding="utf-8"))
        return step, None

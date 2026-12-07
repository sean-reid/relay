"""The two containers a proof goes through: build and export the candidate's file, then verify
the export. No compiled module of the candidate ever reaches the second container."""

import contextlib
import hashlib
import json
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from relay_controller.check_result import SIGNALS, Executed, limit_line, sandbox_failed_line
from relay_controller.container import DockerSandbox, RefusedError, SandboxError
from relay_controller.container_start import Finished
from relay_controller.lean_steps import (
    EXIT_BUDGET_SPENT,
    EXIT_COMPILE_FAILED,
    EXIT_EXPORT_FAILED,
    EXIT_EXPORT_TOO_LARGE,
    EXIT_TRUSTED_UNUSABLE,
    MAX_EXPORT_BYTES,
    PHASE_LINE,
    Ended,
    Plan,
    Step,
    clip_messages,
    parse_verdict,
    results,
)
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.lean_imports import MAX_UPSTREAM_FILE_BYTES, MAX_UPSTREAM_TOTAL_BYTES
from relay_domain.lean_limits import MAX_PROOF_BYTES, refusal

DRIVER = ["python3", "-I", "/opt/relay-lean/driver.py"]
ENVIRONMENT = {"LANG": "C.UTF-8"}
EXPORT = "proof.export"
EXPORT_LOG = "export.log"
MESSAGE_PREFIX = "  | "
MAX_EXPORT_LOG_BYTES = 4096
MAX_VERDICT_BYTES = 4096
UPSTREAM_LIST = "Upstream.json"


def _regular(root: Path, relative: str) -> Path | None:
    """The file at `relative` under `root`, if it is a regular file reached through no link."""
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            return None
    return path if path.is_file() else None


def _trusted_inputs(plan: Plan, root: Path) -> dict[str, Path]:
    """The files that name the project modules and hold their trusted copies, for a container
    that compiles the trusted side. Nothing when the proof imports no project module."""
    modules = [item.module for item in plan.challenge.upstream]
    if len(plan.trusted_upstream) != len(modules):
        raise ValueError("the trusted copies are not those of the upstream files")
    if not modules:
        return {}
    listing = root / UPSTREAM_LIST
    listing.write_text(json.dumps(modules), encoding="utf-8")
    return {
        UPSTREAM_LIST: listing,
        **{f"trusted-{index}.lean": path for index, path in enumerate(plan.trusted_upstream)},
    }


def _candidate_inputs(plan: Plan, tree: Path, root: Path) -> tuple[dict[str, Path], str | None]:
    """The candidate's copy of each upstream file, staged in `root` after it is read once, or
    the line that blames the candidate for a file that is missing, too large, or a fixed file
    that is not the pinned one."""
    files: dict[str, Path] = {}
    total = 0
    for index, item in enumerate(plan.challenge.upstream):
        source = _regular(tree, item.path)
        if source is None:
            return {}, f"the upstream file {item.path} is missing"
        try:
            size = source.stat().st_size
            total += size
            if size > MAX_UPSTREAM_FILE_BYTES or total > MAX_UPSTREAM_TOTAL_BYTES:
                return {}, f"the upstream file {item.path} is too large"
            data = source.read_bytes()
        except OSError:
            return {}, f"the upstream file {item.path} cannot be read"
        if item.owner is None and hashlib.sha256(data).hexdigest() != item.sha256:
            return {}, f"{item.path} differs from its pinned copy, and no task may change it"
        staged = root / f"cand-{index}.lean"
        staged.write_bytes(data)
        files[staged.name] = staged
    return files, None


def _ended(finished: Finished, seconds: int, what: str) -> Step:
    """How a container ended. The driver's exit status says what it found; any other status is
    the image's fault, never the candidate's, and a kill nobody asked for is too."""
    status = finished.status
    if status is None or status == EXIT_BUDGET_SPENT:
        return Step(Ended.TIMED_OUT, status, limit_line(seconds), seconds=seconds)
    if finished.oom_killed:
        return Step(Ended.OUT_OF_MEMORY, status, "killed by the memory limit")
    if status == 0:
        return Step(Ended.PASSED, 0)
    if status == EXIT_TRUSTED_UNUSABLE:
        return Step(Ended.BROKEN, status, "the trusted file is not usable")
    if status in (EXIT_COMPILE_FAILED, EXIT_EXPORT_FAILED, EXIT_EXPORT_TOO_LARGE):
        return Step(Ended.FAILED, status)
    return Step(Ended.BROKEN, status, f"the {what} stopped with status {status}")


def _candidate_phase(log: Path) -> bool:
    """Whether the build had begun to run the candidate's code. The driver prints its marker
    first and the log keeps its head, so nothing the candidate does can hide it."""
    with contextlib.suppress(OSError), log.open("rb") as handle:
        return PHASE_LINE.encode() in handle.read(1 << 20).splitlines()
    return False


def _by_phase(step: Step, candidate_ran: bool) -> Step:
    """A build that ended abnormally: the candidate's end once its code ran, else the image's."""
    status = step.status
    if not candidate_ran:
        if step.ended is Ended.OUT_OF_MEMORY:
            detail = "the build was killed by the memory limit before the proof compiled"
            return Step(Ended.BROKEN, status, detail)
        return step
    if step.ended is Ended.OUT_OF_MEMORY:
        return step
    if status is not None and status in SIGNALS:
        return Step(Ended.SIGNALLED, status, f"killed by signal {status - 128}", status - 128)
    detail = f"the build stopped with status {status} while it compiled the proof"
    return Step(Ended.FAILED, status, detail)


def _write_export_log(root: Path, out: Path, size: int | None) -> None:
    """What the verify checks' log says when the export failed: the size it reached and the
    exporter's last messages, cleaned like the compiler's."""
    lines = [f"export size: {size} bytes, limit {MAX_EXPORT_BYTES} bytes"] if size else []
    report = _regular(out, EXPORT_LOG)
    if report is not None:
        with report.open("rb") as handle:
            heading = (
                "exporter messages as the build container left them, not the verifier's words:"
            )
            shown = clip_messages(handle.read(MAX_EXPORT_LOG_BYTES)).splitlines()
            lines += [heading, *(f"{MESSAGE_PREFIX}{line}" for line in shown)]
    (root / EXPORT_LOG).write_text("\n".join(lines) + "\n" if lines else "", encoding="utf-8")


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
    ) -> dict[str, Executed]:
        """Build once, verify once on that build's export, and give each check its own result."""
        with tempfile.TemporaryDirectory(prefix="relay-lean-") as scratch:
            root = Path(scratch)
            build_log, verify_log = root / "build.log", root / "verify.log"
            build_log.touch()
            verify_log.touch()
            verify: Step | None = None
            verdict: dict[str, str] | None = None
            export, build = self.build(plan, tree, trusted, root, build_log)
            if export is not None:
                verify, verdict = self.verify(plan, export, trusted, root, verify_log)
            found = results(
                definitions,
                build,
                build_log.read_bytes()[: 1 << 20],
                export is not None,
                verify,
                verdict,
            )
            if export is None and (root / EXPORT_LOG).is_file():
                verify_log.write_bytes((root / EXPORT_LOG).read_bytes())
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

    def build(
        self, plan: Plan, tree: Path, trusted: Path, root: Path, log: Path
    ) -> tuple[Path | None, Step]:
        proof = _regular(tree, plan.proof_file)
        if proof is None:
            return None, Step(Ended.FAILED, None, "the proof file is missing")
        length = proof.stat().st_size
        if length > MAX_PROOF_BYTES:
            line = f"the proof file is {length} bytes, over the limit of {MAX_PROOF_BYTES}"
            return None, Step(Ended.FAILED, None, line)
        try:
            text = proof.read_bytes().decode(errors="replace")
        except OSError:
            return None, Step(Ended.FAILED, None, "the proof file cannot be read")
        if (asked := refusal(text, plan.proof_file)) is not None:
            return None, Step(Ended.FAILED, None, asked)
        staged, blame = _candidate_inputs(plan, tree, root)
        if blame is not None:
            return None, Step(Ended.FAILED, None, blame)
        try:
            finished, out = self._step(
                [*DRIVER, "build"],
                root,
                "build",
                {
                    "Proof.lean": proof,
                    "Trusted.lean": trusted,
                    **_trusted_inputs(plan, root),
                    **staged,
                },
                plan.build_seconds,
                log,
            )
        except RefusedError:
            return None, Step(Ended.FAILED, None, "the build left output that is not accepted")
        except SandboxError as error:
            return None, Step(Ended.BROKEN, None, sandbox_failed_line(error))
        step = _ended(finished, plan.build_seconds, "build")
        if step.ended in (Ended.BROKEN, Ended.OUT_OF_MEMORY):
            step = _by_phase(step, _candidate_phase(log))
        built = _regular(out, EXPORT)
        size = built.stat().st_size if built is not None else None
        exporting = step.status in (EXIT_EXPORT_FAILED, EXIT_EXPORT_TOO_LARGE)
        if exporting or step.ended is Ended.PASSED:
            reached = size is not None and size >= MAX_EXPORT_BYTES
            if reached or exporting:
                _write_export_log(root, out, size)
                return None, Step(Ended.PASSED, EXIT_EXPORT_TOO_LARGE if reached else step.status)
        if step.ended is not Ended.PASSED:
            return None, step
        if built is None:
            return None, Step(Ended.PASSED, EXIT_EXPORT_FAILED)
        kept = root / EXPORT
        shutil.copyfile(built, kept)
        return kept, step

    def verify(
        self, plan: Plan, export: Path, trusted: Path, root: Path, log: Path
    ) -> tuple[Step, dict[str, str] | None]:
        try:
            finished, out = self._step(
                [*DRIVER, "verify", str(plan.verify_seconds), *plan.allowed_axioms],
                root,
                "verify",
                {EXPORT: export, "Trusted.lean": trusted, **_trusted_inputs(plan, root)},
                plan.verify_seconds,
                log,
            )
        except (SandboxError, RefusedError) as error:
            return Step(Ended.BROKEN, None, sandbox_failed_line(error)), None
        step = _ended(finished, plan.verify_seconds, "verification")
        written = _regular(out, "verdict.txt")
        if step.ended is not Ended.PASSED or written is None:
            return step, None
        if written.stat().st_size > MAX_VERDICT_BYTES:
            return step, None
        with contextlib.suppress(UnicodeDecodeError):
            return step, parse_verdict(written.read_text(encoding="utf-8"))
        return step, None

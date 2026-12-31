"""The three containers a proof goes through: compile the trusted side, build and export the
candidate's file, then verify the export. The trusted side is compiled once, from the trusted
files alone, and the verify container reads it. No compiled module of the candidate ever reaches
another container."""

import contextlib
import dataclasses
import hashlib
import json
import logging
import math
import shutil
import tempfile
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from relay_controller.check_result import SIGNALS, Executed, limit_line, sandbox_failed_line
from relay_controller.container import DockerSandbox, RefusedError, SandboxError
from relay_controller.container_start import Finished
from relay_controller.crashes import host_disk_full
from relay_controller.lean_cache import (
    AUDIT_SECONDS,
    MAX_OLEAN_BYTES,
    Hit,
    LeanCache,
    module_keys,
    olean_path,
    project_imports,
    sha256_of,
    take_audit,
)
from relay_controller.lean_digest import (
    CACHED,
    LISTING,
    PROOF,
    THEOREM,
    TRUSTED,
    Observed,
    cached_name,
    candidate_name,
    input_digest,
    trusted_name,
)
from relay_controller.lean_limits import refusal
from relay_controller.lean_steps import (
    EXIT_BUDGET_SPENT,
    EXIT_CHECKER_KILLED,
    EXIT_COMPILE_FAILED,
    EXIT_COMPILE_KILLED,
    EXIT_EXPORT_FAILED,
    EXIT_EXPORT_TOO_LARGE,
    EXIT_TRUSTED_UNUSABLE,
    MAX_EXPORT_BYTES,
    PHASE_LINE,
    UNKNOWN_THEOREM_CHECK,
    Ended,
    Plan,
    Step,
    clip_messages,
    parse_verdict,
    results,
)
from relay_controller.sandbox_memory import MEMORY_KILLED
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.lean_imports import MAX_UPSTREAM_FILE_BYTES, MAX_UPSTREAM_TOTAL_BYTES

LOG = logging.getLogger("relay.lean-container")
DRIVER = ["python3", "-I", "/opt/relay-lean/driver.py"]
ENVIRONMENT = {"LANG": "C.UTF-8"}
EXPORT = "proof.export"
TARGETS = "Targets.json"
OLEANS = "trusted-oleans"
TRUSTED_TARGETS = "targets.json"
TRUSTED_OLEANS = "oleans"
MAX_TARGETS_BYTES = 1 << 20
DERIVED = {"trust": (), "build": (TARGETS,), "verify": (EXPORT, TARGETS, OLEANS)}
MAX_PROOF_BYTES = 1 << 20
_OTHER_THEOREM = (
    "the verifier found the theorem {theorem}, which is not the one the challenge names"
)
EXPORT_LOG = "export.log"
MESSAGE_PREFIX = "  | "
MAX_EXPORT_LOG_BYTES = 4096
MAX_VERDICT_BYTES = 4096
MIN_COMPILE_SECONDS = 30
LIMITS = {
    "proof_bytes": MAX_PROOF_BYTES,
    "upstream_file_bytes": MAX_UPSTREAM_FILE_BYTES,
    "upstream_total_bytes": MAX_UPSTREAM_TOTAL_BYTES,
    "export_bytes": MAX_EXPORT_BYTES,
    "export_log_bytes": MAX_EXPORT_LOG_BYTES,
    "verdict_bytes": MAX_VERDICT_BYTES,
    "targets_bytes": MAX_TARGETS_BYTES,
}


def _regular(root: Path, relative: str) -> Path | None:
    """The file at `relative` under `root`, if it is a regular file reached through no link."""
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            return None
    return path if path.is_file() else None


def _stage_trusted(plan: Plan, trusted: Path, root: Path, observed: Observed) -> tuple[Path, Plan]:
    """Copies in `root` of the trusted file and of the trusted copy of each upstream file, each
    read once: the bytes hashed are the bytes written, and the containers mount the copies."""

    def copy(source: Path, name: str, *labels: str) -> Path:
        data = source.read_bytes()
        target = root / name
        target.write_bytes(data)
        observed.stage(name, target, data, *labels)
        return target

    upstream = plan.challenge.upstream
    if len(plan.trusted_upstream) != len(upstream):
        raise ValueError("the trusted copies are not those of the upstream files")
    staged = tuple(
        copy(source, trusted_name(index), item.module)
        for index, (item, source) in enumerate(zip(upstream, plan.trusted_upstream, strict=True))
    )
    target = plan.challenge.target or ""
    return copy(trusted, TRUSTED, target), dataclasses.replace(plan, trusted_upstream=staged)


@dataclass(frozen=True)
class Chain:
    """The project modules of a plan and the key of each, read from the trusted copies."""

    image: str
    modules: list[str]
    imports: list[tuple[int, ...] | None]
    keys: list[str | None]


def chain_of(
    plan: Plan, image: str, sources: Sequence[Path], environment: Mapping[str, str]
) -> Chain | None:
    """The key of each project module of `plan`, from the bytes of `sources`, the trusted copy
    of each in order. None when a copy is not the file its pin names."""
    upstream = plan.challenge.upstream
    if len(sources) != len(upstream):
        return None
    data = [source.read_bytes() for source in sources]
    hashes = [hashlib.sha256(item).hexdigest() for item in data]
    if hashes != [item.sha256 for item in upstream]:
        return None
    modules = [item.module for item in upstream]
    imports = project_imports(modules, [item.decode("utf-8", "replace") for item in data])
    return Chain(image, modules, imports, module_keys(image, environment, modules, hashes, imports))


def _closure(imports: Sequence[tuple[int, ...] | None], index: int) -> list[int]:
    """The indices of every module the one at `index` imports, directly or not, in order."""
    found: set[int] = set()
    todo = [index]
    while todo:
        for other in imports[todo.pop()] or ():
            if other not in found:
                found.add(other)
                todo.append(other)
    return sorted(found)


def _listing_input(plan: Plan, root: Path, observed: Observed | None = None) -> dict[str, Path]:
    """The file that names the project modules, for a container that compiles them. Nothing
    when the proof imports no project module."""
    modules = [item.module for item in plan.challenge.upstream]
    if len(plan.trusted_upstream) != len(modules):
        raise ValueError("the trusted copies are not those of the upstream files")
    if not modules:
        return {}
    listing = root / LISTING
    text = json.dumps(modules)
    listing.write_text(text, encoding="utf-8")
    if observed is not None:
        observed.stage(LISTING, listing, text.encode("utf-8"), "modules")
    return {LISTING: listing}


def trusted_inputs(plan: Plan, root: Path, observed: Observed | None = None) -> dict[str, Path]:
    """The files that name the project modules and hold their trusted copies, for the container
    that compiles the trusted side."""
    listing = _listing_input(plan, root, observed)
    if not listing:
        return {}
    return {
        **listing,
        **{trusted_name(index): path for index, path in enumerate(plan.trusted_upstream)},
    }


def _theorem_input(plan: Plan, root: Path, observed: Observed | None = None) -> dict[str, Path]:
    """The file that names the theorem the verify container must find among the targets.
    Nothing when the challenge names none."""
    theorem = plan.challenge.theorem
    if theorem is None:
        return {}
    path = root / THEOREM
    path.write_text(theorem, encoding="utf-8")
    if observed is not None:
        observed.stage(THEOREM, path, theorem.encode("utf-8"), "theorem")
    return {THEOREM: path}


def _candidate_inputs(
    plan: Plan, tree: Path, root: Path, observed: Observed | None = None
) -> tuple[dict[str, Path], str | None]:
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
        if item.owner is not None and (reason := refusal(data.decode("utf-8", "replace"))):
            return {}, f"the upstream file {item.path} {reason}"
        staged = root / candidate_name(index)
        staged.write_bytes(data)
        if observed is not None:
            observed.stage(staged.name, staged, data, item.module, str(item.path))
        files[staged.name] = staged
    return files, None


def _compile_failed(finished: Finished, full: bool) -> bool:
    """Whether a warm container that left no file to keep did so by the module's own doing: it
    did not compile, it exited cleanly without an acceptable file, or it ran out of its whole
    time limit. A memory kill or a machine fault is none of these."""
    if _memory_ended(finished):
        return False
    if finished.status in (0, EXIT_TRUSTED_UNUSABLE):
        return True
    return full and finished.status in (None, EXIT_BUDGET_SPENT)


def _memory_ended(finished: Finished) -> bool:
    """Whether the memory limit ended the container. The driver reports a compiler that SIGKILL
    ended with its own status, since Docker does not always flag the container."""
    return finished.memory_killed or finished.status == EXIT_COMPILE_KILLED


def ended(finished: Finished, seconds: int, what: str) -> Step:
    """How a container ended. The driver's exit status says what it found; any other status is
    the image's fault, never the candidate's, and a kill nobody asked for is too."""
    status = finished.status
    if status is None or status == EXIT_BUDGET_SPENT:
        return Step(Ended.TIMED_OUT, status, limit_line(seconds), seconds=seconds)
    memory = _memory_ended(finished)
    if memory and finished.limit is not None and finished.limit.lowered:
        return Step(Ended.BROKEN, status, finished.killed())
    if memory:
        return Step(Ended.OUT_OF_MEMORY, status, finished.killed())
    if status == 0:
        return Step(Ended.PASSED, 0)
    if status == EXIT_TRUSTED_UNUSABLE:
        return Step(Ended.BROKEN, status, "the trusted file is not usable")
    if status == EXIT_CHECKER_KILLED:
        return Step(Ended.BROKEN, status, "the proof checker was killed by the machine")
    if status in (EXIT_COMPILE_FAILED, EXIT_EXPORT_FAILED, EXIT_EXPORT_TOO_LARGE):
        return Step(Ended.FAILED, status)
    return Step(Ended.BROKEN, status, f"the {what} stopped with status {status}")


def _not_accepted(what: str) -> Step:
    return Step(Ended.FAILED, None, f"the {what} left output that is not accepted")


def _overfilled(error: RefusedError, what: str) -> str:
    """The line for a step whose container wrote more than it may, or nothing."""
    done = error.finished
    return f"the {what} was {done.over_scratch()}" if done and done.overfilled else ""


def _candidate_phase(log: Path) -> bool:
    """Whether the build had begun to run the candidate's code. The driver prints its marker
    first and the log keeps its head, so nothing the candidate does can hide it."""
    with contextlib.suppress(OSError), log.open("rb") as handle:
        return PHASE_LINE.encode() in handle.read(1 << 20).splitlines()
    return False


def _by_phase(step: Step, candidate_ran: bool) -> Step:
    """A build that ended abnormally: the candidate's end once its code ran, else the image's."""
    status = step.status
    if step.ended is Ended.BROKEN and step.detail.startswith(MEMORY_KILLED):
        return step
    if not candidate_ran:
        if step.ended is Ended.OUT_OF_MEMORY:
            head, sep, tail = step.detail.partition(" (")
            detail = f"the build was {head} before the proof compiled{sep}{tail}"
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


@dataclass
class Prepared:
    """A group's inputs as staged under `root`: what the containers will mount, and the record
    of how each file was read. `blame` is the build's end when staging found the candidate at
    fault, and then no container runs. `compiled` is set once the trust container has left the
    target list and the trusted modules where the other two containers mount them."""

    plan: Plan
    trusted: Path
    root: Path
    observed: Observed
    proof: Path | None = None
    candidate: dict[str, Path] = field(default_factory=dict)
    blame: Step | None = None
    compiled: bool = False
    stack: contextlib.ExitStack | None = None
    image: str | None = None
    keys: list[str | None] = field(default_factory=list)
    imports: list[tuple[int, ...] | None] = field(default_factory=list)
    trust_hits: dict[int, Hit] = field(default_factory=dict)
    build_hits: dict[int, Hit] = field(default_factory=dict)


def _stage_candidate(plan: Plan, tree: Path, root: Path, observed: Observed) -> Prepared:
    prepared = Prepared(plan, root / TRUSTED, root, observed)
    source = _regular(tree, plan.proof_file)
    if source is None:
        prepared.blame = Step(Ended.FAILED, None, "the proof file is missing")
        return prepared
    size = source.stat().st_size
    text = source.read_bytes() if size <= MAX_PROOF_BYTES else b""
    if size > MAX_PROOF_BYTES or len(text) > MAX_PROOF_BYTES:
        detail = f"the proof file is too large: {size} bytes, the limit is {MAX_PROOF_BYTES} bytes"
        prepared.blame = Step(Ended.FAILED, None, detail)
        return prepared
    if (reason := refusal(text.decode("utf-8", errors="replace"))) is not None:
        prepared.blame = Step(Ended.FAILED, None, f"the proof file {reason}")
        return prepared
    proof = root / PROOF
    proof.write_bytes(text)
    observed.stage(PROOF, proof, text, plan.proof_file)
    files, blame = _candidate_inputs(plan, tree, root, observed)
    if blame is not None:
        prepared.blame = Step(Ended.FAILED, None, blame)
        return prepared
    prepared.proof, prepared.candidate = proof, files
    return prepared


def _trust_argv(plan: Plan) -> list[str]:
    return [*DRIVER, "trust", str(plan.verify_seconds)]


def _build_argv() -> list[str]:
    return [*DRIVER, "build"]


def _verify_argv(plan: Plan) -> list[str]:
    return [*DRIVER, "verify", str(plan.verify_seconds), *plan.allowed_axioms]


def cached_inputs(root: Path, step: str, hits: Mapping[int, Hit]) -> dict[str, Path]:
    """The compiled files a container is given instead of compiling their modules, and the list
    that says which modules they are. Nothing without a hit."""
    if not hits:
        return {}
    listing = root / f"{step}-{CACHED}"
    listing.write_text(json.dumps(sorted(hits)), encoding="utf-8")
    return {CACHED: listing, **{cached_name(index): hit.path for index, hit in hits.items()}}


def _trust_files(prepared: Prepared, observed: Observed | None) -> dict[str, Path]:
    return {
        TRUSTED: prepared.trusted,
        **trusted_inputs(prepared.plan, prepared.root, observed),
        **cached_inputs(prepared.root, "trust", prepared.trust_hits),
    }


def _build_files(prepared: Prepared, observed: Observed | None) -> dict[str, Path]:
    assert prepared.proof is not None
    return {
        PROOF: prepared.proof,
        TARGETS: prepared.root / TARGETS,
        **_listing_input(prepared.plan, prepared.root, observed),
        **prepared.candidate,
        **cached_inputs(prepared.root, "build", prepared.build_hits),
    }


def _verify_files(prepared: Prepared, export: Path, observed: Observed | None) -> dict[str, Path]:
    return {
        EXPORT: export,
        TARGETS: prepared.root / TARGETS,
        OLEANS: prepared.root / OLEANS,
        **_theorem_input(prepared.plan, prepared.root, observed),
    }


Decide = Callable[[str | None], dict[str, Executed] | None]


class LeanContainers:
    def __init__(self, sandbox: DockerSandbox, cache: LeanCache | None = None) -> None:
        self._sandbox = sandbox
        self._cache = cache

    def run(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Decide | None = None,
    ) -> dict[str, Executed]:
        """Build once, verify once on that build's export, and give each check its own result.

        `reuse` is asked, before any container starts, whether the results of an earlier run
        stand for the digest these inputs would have; what it returns is the answer. Any error
        while it is asked means the containers run."""
        with (
            tempfile.TemporaryDirectory(prefix="relay-lean-") as scratch,
            contextlib.ExitStack() as held,
        ):
            root = Path(scratch)
            observed = Observed()
            trusted, plan = _stage_trusted(plan, trusted, root, observed)
            prepared = _stage_candidate(plan, tree, root, observed)
            prepared.trusted = trusted
            prepared.stack = held
            self._look_up(prepared)
            if reuse is not None:
                standing = self._standing(prepared, definitions, reuse)
                if standing is not None:
                    return standing
            build_log, verify_log = root / "build.log", root / "verify.log"
            build_log.touch()
            verify_log.touch()
            verify: Step | None = None
            verdict: dict[str, str] | None = None
            export, build = self._build(prepared, build_log)
            if export is not None:
                verify, verdict = self._verify(prepared, export, verify_log)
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
            digest = self._digest(observed, plan, definitions)
            self._audit_sampled(prepared)
            return {check_id: done._replace(digest=digest) for check_id, done in found.items()}

    def _standing(
        self, prepared: Prepared, definitions: Sequence[CheckDefinition], reuse: Decide
    ) -> dict[str, Executed] | None:
        try:
            return reuse(self._predicted(prepared, definitions))
        except Exception:
            return None

    def _predicted(self, prepared: Prepared, definitions: Sequence[CheckDefinition]) -> str | None:
        """The digest the group would have if it ran now, from its staged files and the content
        id of the image a container would be created from; None when either is not known."""
        if prepared.blame is not None:
            return None
        image = self._sandbox.image_id()
        if image is None:
            return None
        plan = prepared.plan
        ahead = prepared.observed.copy()
        modules = [item.module for item in plan.challenge.upstream]
        if modules and all(index in prepared.trust_hits for index in range(len(modules))):
            ahead.oleans = {
                module: prepared.trust_hits[index].sha256 for index, module in enumerate(modules)
            }
        ahead.mounted(
            "trust",
            _trust_argv(plan),
            ENVIRONMENT,
            plan.verify_seconds,
            _trust_files(prepared, ahead),
        )
        ahead.ran("trust", image)
        ahead.mounted(
            "build",
            _build_argv(),
            ENVIRONMENT,
            plan.build_seconds,
            _build_files(prepared, ahead),
            derived=DERIVED["build"],
        )
        ahead.ran("build", image)
        ahead.mounted(
            "verify",
            _verify_argv(plan),
            ENVIRONMENT,
            plan.verify_seconds,
            _verify_files(prepared, prepared.root / EXPORT, ahead),
            derived=DERIVED["verify"],
        )
        ahead.ran("verify", image)
        return self._digest(ahead, plan, definitions)

    def _digest(
        self, observed: Observed, plan: Plan, definitions: Sequence[CheckDefinition]
    ) -> str | None:
        """The digest of this group's inputs. Whatever goes wrong while it is worked out leaves
        none, and never changes what a check found."""
        try:
            settings = {"sandbox": self._sandbox.settings(), "limits": LIMITS}
            return input_digest(observed, plan, definitions, settings)
        except Exception:
            return None

    def _step(
        self,
        argv: list[str],
        root: Path,
        name: str,
        files: Mapping[str, Path],
        seconds: int,
        log: Path,
        observed: Observed | None = None,
    ) -> tuple[Finished, Path]:
        """One container on a scratch directory made for it alone and thrown away after."""
        work, out = root / f"{name}-work", root / f"{name}-out"
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)
        work.mkdir()
        out.mkdir()
        if observed is not None:
            observed.mounted(name, argv, ENVIRONMENT, seconds, files, derived=DERIVED.get(name, ()))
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
        if observed is not None:
            observed.ran(name, finished.image)
        return finished, out

    def _trust(
        self, prepared: Prepared, log: Path, observed: Observed | None = None
    ) -> Step | None:
        """Compile the trusted side in a container that holds no file of the candidate's, and
        leave its target list and compiled modules where the build and verify containers mount
        them. None when it passed; otherwise how it ended, with its log copied to `log`. A
        trusted side that is unusable with cached modules in it is tried once more without them,
        and the entries it was given are evicted if that passes."""
        stopped = self._trust_once(prepared, log, observed)
        unusable = stopped is not None and stopped.status == EXIT_TRUSTED_UNUSABLE
        if unusable and prepared.trust_hits and self._cache is not None:
            LOG.warning("the trusted side was unusable with cached modules; compiling it afresh")
            suspect = [key for i in prepared.trust_hits if (key := prepared.keys[i]) is not None]
            prepared.trust_hits = {}
            stopped = self._trust_once(prepared, log, observed)
            if stopped is None:
                self._cache.evict(suspect)
        return stopped

    def _trust_once(
        self, prepared: Prepared, log: Path, observed: Observed | None = None
    ) -> Step | None:
        plan, root = prepared.plan, prepared.root
        observed = observed or prepared.observed
        trust_log = root / "trust.log"
        trust_log.touch()
        try:
            finished, out = self._step(
                _trust_argv(plan),
                root,
                "trust",
                _trust_files(prepared, observed),
                plan.verify_seconds,
                trust_log,
                observed,
            )
        except RefusedError as error:
            detail = _overfilled(error, "trusted build")
            return Step(
                Ended.BROKEN, None, detail or "the trusted build left output that is not accepted"
            )
        except SandboxError as error:
            return Step(Ended.BROKEN, None, sandbox_failed_line(error))
        step = ended(finished, plan.verify_seconds, "trusted build")
        if step.ended is Ended.FAILED:
            detail = f"the trusted build stopped with status {step.status}"
            step = Step(Ended.BROKEN, step.status, detail)
        if step.ended is Ended.OUT_OF_MEMORY:
            step = _by_phase(step, False)
        if step.ended is Ended.TIMED_OUT:
            seconds = plan.verify_seconds
            detail = f"the trusted build {limit_line(seconds)}"
            step = Step(Ended.TIMED_OUT, step.status, detail, seconds=seconds)
        if step.ended is Ended.PASSED:
            try:
                step = self._keep(prepared, out, step, observed)
            except OSError as error:
                if host_disk_full(error):
                    raise
                step = Step(Ended.BROKEN, step.status, "the trusted build's result was not kept")
        if step.ended is not Ended.PASSED:
            shutil.copyfile(trust_log, log)
            return step
        prepared.compiled = True
        return None

    def _keep(self, prepared: Prepared, out: Path, step: Step, observed: Observed) -> Step:
        """Move what the trust container left to where the other containers mount it, or say it
        left no usable result. The hash of each project module's file, as the verify container
        will read it, goes into `observed`."""
        root = prepared.root
        targets, oleans = _regular(out, TRUSTED_TARGETS), out / TRUSTED_OLEANS
        if (
            targets is None
            or targets.stat().st_size > MAX_TARGETS_BYTES
            or oleans.is_symlink()
            or not oleans.is_dir()
        ):
            return Step(Ended.BROKEN, step.status, "the trusted build left no usable result")
        shutil.copyfile(targets, root / TARGETS)
        shutil.rmtree(root / OLEANS, ignore_errors=True)
        oleans.replace(root / OLEANS)
        found = {
            item.module: _regular(root / OLEANS, olean_path(item.module))
            for item in prepared.plan.challenge.upstream
        }
        if all(path is not None for path in found.values()):
            observed.oleans = {
                module: sha256_of(path) for module, path in found.items() if path is not None
            }
        return step

    def build(
        self,
        plan: Plan,
        tree: Path,
        trusted: Path,
        root: Path,
        log: Path,
        observed: Observed | None = None,
    ) -> tuple[Path | None, Step]:
        prepared = _stage_candidate(plan, tree, root, observed or Observed())
        prepared.trusted = trusted
        return self._build(prepared, log, observed)

    def _build(
        self, prepared: Prepared, log: Path, observed: Observed | None = None
    ) -> tuple[Path | None, Step]:
        if prepared.blame is not None:
            return None, prepared.blame
        plan, root = prepared.plan, prepared.root
        observed = observed or prepared.observed
        if not prepared.compiled and (stopped := self._trust(prepared, log, observed)) is not None:
            return None, stopped
        self._look_up_build(prepared)
        try:
            finished, out = self._step(
                _build_argv(),
                root,
                "build",
                _build_files(prepared, observed),
                plan.build_seconds,
                log,
                observed,
            )
        except RefusedError as error:
            if detail := _overfilled(error, "build"):
                return None, Step(Ended.FAILED, None, detail)
            return None, _not_accepted("build")
        except SandboxError as error:
            return None, Step(Ended.BROKEN, None, sandbox_failed_line(error))
        step = ended(finished, plan.build_seconds, "build")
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
        self,
        plan: Plan,
        export: Path,
        trusted: Path,
        root: Path,
        log: Path,
        observed: Observed | None = None,
    ) -> tuple[Step, dict[str, str] | None]:
        prepared = Prepared(plan, trusted, root, observed or Observed())
        return self._verify(prepared, export, log, observed)

    def _verify(
        self, prepared: Prepared, export: Path, log: Path, observed: Observed | None = None
    ) -> tuple[Step, dict[str, str] | None]:
        plan, root = prepared.plan, prepared.root
        observed = observed or prepared.observed
        if not prepared.compiled and (stopped := self._trust(prepared, log, observed)) is not None:
            return stopped, None
        try:
            finished, out = self._step(
                _verify_argv(plan),
                root,
                "verify",
                _verify_files(prepared, export, observed),
                plan.verify_seconds,
                log,
                observed,
            )
        except RefusedError as error:
            # The candidate is blamed only for a tree a finished driver left and this machine read.
            done, seconds = error.finished, plan.verify_seconds
            if detail := _overfilled(error, "verification"):
                return Step(Ended.FAILED, None, detail), None
            completed = (
                done is not None and ended(done, seconds, "verification").ended is Ended.PASSED
            )
            if completed and not isinstance(error.__cause__, OSError):
                return _not_accepted("verification"), None
            return Step(Ended.BROKEN, None, sandbox_failed_line(error)), None
        except SandboxError as error:
            return Step(Ended.BROKEN, None, sandbox_failed_line(error)), None
        step = ended(finished, plan.verify_seconds, "verification")
        written = _regular(out, "verdict.txt")
        if step.ended is not Ended.PASSED or written is None:
            return step, None
        if written.stat().st_size > MAX_VERDICT_BYTES:
            return step, None
        with contextlib.suppress(UnicodeDecodeError):
            text = written.read_text(encoding="utf-8")
            asked = plan.challenge.theorem is not None
            found = parse_verdict(text, asked)
            if found is None and asked and parse_verdict(text) is not None:
                return Step(step.ended, step.status, UNKNOWN_THEOREM_CHECK), None
            if found is not None and asked and found.get("theorem") != plan.challenge.theorem:
                return Step(
                    step.ended, step.status, _OTHER_THEOREM.format(theorem=found["theorem"])
                ), None
            return step, found
        return step, None

    def _look_up(self, prepared: Prepared) -> None:
        """Work out the key of each trusted project module and take the entries that exist for
        the trust container. Any trouble leaves the containers to compile every module."""
        cache, stack, plan = self._cache, prepared.stack, prepared.plan
        if cache is None or stack is None or prepared.blame is not None:
            return
        if not plan.challenge.upstream:
            return
        try:
            image = self._sandbox.image_id()
            if image is None:
                return
            cache.use_image(plan.environment, image)
            staged = [
                prepared.observed.files[trusted_name(index)].path
                for index in range(len(plan.challenge.upstream))
            ]
            found = chain_of(plan, image, staged, self._compile_inputs())
            if found is None:
                return
            prepared.image, prepared.imports, prepared.keys = image, found.imports, found.keys
            prepared.trust_hits = cache.hits(
                stack, found.keys, range(len(found.modules)), prepared.root / "cached"
            )
        except Exception:
            LOG.warning("the compiled-module cache could not be read", exc_info=True)
            prepared.trust_hits = {}

    def _look_up_build(self, prepared: Prepared) -> None:
        """The entries the build container may take: a module whose candidate copy has the hash
        of the trusted copy, and whose imports all do, while the image is the one the keys name."""
        cache, stack = self._cache, prepared.stack
        if cache is None or stack is None or not prepared.keys:
            return
        try:
            if self._sandbox.image_id() != prepared.image:
                return
            files = prepared.observed.files
            same: list[bool] = []
            for index, wanted in enumerate(prepared.imports):
                equal = files[candidate_name(index)].sha256 == files[trusted_name(index)].sha256
                same.append(equal and wanted is not None and all(same[other] for other in wanted))
            chosen = [index for index, ok in enumerate(same) if ok]
            prepared.build_hits = cache.hits(stack, prepared.keys, chosen, prepared.root / "cached")
        except Exception:
            LOG.warning("the compiled-module cache could not be read", exc_info=True)
            prepared.build_hits = {}

    def _compile_inputs(self) -> dict[str, str]:
        return self._sandbox.compile_inputs(ENVIRONMENT)

    def _compile_one(
        self,
        chain: Chain,
        index: int,
        sources: Sequence[Path],
        compiled: Mapping[int, Path],
        root: Path,
        seconds: int,
    ) -> tuple[Finished, Path | None]:
        """Compile the module at `index` in a container of its own, which holds the trusted copy
        and the compiled file in `compiled` of each module it imports, and nothing of any
        candidate's. The one file read back is the module's, and there is none when the container
        did not pass or did not run the image of the chain."""
        needs = _closure(chain.imports, index)
        order = [*needs, index]
        names = root / f"one-{index}-{LISTING}"
        names.write_text(json.dumps([chain.modules[i] for i in order]), encoding="utf-8")
        files = {LISTING: names, **{trusted_name(n): sources[i] for n, i in enumerate(order)}}
        if needs:
            given = root / f"one-{index}-{CACHED}"
            given.write_text(json.dumps(list(range(len(needs)))), encoding="utf-8")
            files[CACHED] = given
            files |= {cached_name(n): compiled[i] for n, i in enumerate(needs)}
        log = root / f"one-{index}.log"
        log.touch()
        argv = [*DRIVER, "warm", str(seconds)]
        finished, out = self._step(argv, root, "warm", files, seconds, log)
        if (
            finished.image != chain.image
            or ended(finished, seconds, "warm").ended is not Ended.PASSED
        ):
            return finished, None
        made = _regular(out / TRUSTED_OLEANS, olean_path(chain.modules[index]))
        if made is None or made.stat().st_size > MAX_OLEAN_BYTES:
            return finished, None
        kept = root / f"one-{index}.olean"
        shutil.copyfile(made, kept)
        return finished, kept

    def warm(self, plan: Plan, left: Callable[[], float] = lambda: math.inf) -> int:
        """Compile and keep each project module of `plan` the cache does not have, one container
        each, so the tasks that import them find them. `left` says how many seconds may still be
        spent. A module that fails is not tried again by this process. Returns how many were
        kept. Each trusted copy is read once, and the containers are given that copy."""
        cache, upstream = self._cache, plan.challenge.upstream
        if cache is None or not upstream or len(plan.trusted_upstream) != len(upstream):
            return 0
        kept = 0
        try:
            image = self._sandbox.image_id()
            if image is None:
                return 0
            cache.use_image(plan.environment, image)
            with (
                tempfile.TemporaryDirectory(prefix="relay-warm-") as scratch,
                contextlib.ExitStack() as held,
            ):
                root = Path(scratch)
                copies = []
                for index, source in enumerate(plan.trusted_upstream):
                    target = root / trusted_name(index)
                    target.write_bytes(source.read_bytes())
                    copies.append(target)
                chain = chain_of(plan, image, copies, self._compile_inputs())
                if chain is None:
                    return 0
                hits = cache.hits(held, chain.keys, range(len(chain.modules)), root / "cached")
                for index, key in enumerate(chain.keys):
                    if key is None or index in hits or key in cache.failed:
                        continue
                    needs = _closure(chain.imports, index)
                    if any(other not in hits for other in needs):
                        continue
                    wanted = [*needs, index]
                    current = cache.hits(held, chain.keys, wanted, root / "cached")
                    for other in wanted:
                        hits.pop(other, None)
                    hits |= current
                    if index in current or any(other not in current for other in needs):
                        continue
                    seconds = int(min(plan.verify_seconds, left()))
                    if seconds < MIN_COMPILE_SECONDS:
                        break
                    compiled = {other: current[other].path for other in needs}
                    try:
                        finished, made = self._compile_one(
                            chain, index, copies, compiled, root, seconds
                        )
                    except RefusedError:
                        LOG.warning("%s left output that is not accepted", chain.modules[index])
                        cache.failed.add(key)
                        continue
                    except SandboxError:
                        LOG.warning("%s was not warmed", chain.modules[index], exc_info=True)
                        continue
                    if finished.image != image:
                        break
                    if made is None:
                        if _compile_failed(finished, seconds >= plan.verify_seconds):
                            cache.failed.add(key)
                        continue
                    below = {
                        k: current[i].sha256 for i in needs if (k := chain.keys[i]) is not None
                    }
                    if cache.store(key, chain.modules[index], image, made, below):
                        kept += 1
                        hits |= cache.hits(held, chain.keys, [index], root / "cached")
                cache.prune(frozenset(key for key in chain.keys if key is not None))
        except (SandboxError, RefusedError, ValueError):
            LOG.warning("the compiled-module cache was not warmed", exc_info=True)
        except OSError as error:
            if host_disk_full(error):
                raise
            LOG.warning("the compiled-module cache was not warmed", exc_info=True)
        return kept

    def _audit_sampled(self, prepared: Prepared) -> None:
        """For one run in a sample, recompile the chain whose cached modules it used and compare.
        It runs on the step's own thread, so its containers are inside the step's slot, one at a
        time. Nothing that goes wrong here changes what a check found."""
        cache, image = self._cache, prepared.image
        used = [*prepared.trust_hits.items(), *prepared.build_hits.items()]
        if cache is None or image is None or not used or not cache.sampled():
            return
        if not cache.auditing.acquire(blocking=False):
            return
        if not take_audit():
            cache.auditing.release()
            return
        try:
            with tempfile.TemporaryDirectory(prefix="relay-audit-") as directory:
                chain = Chain(
                    image,
                    [item.module for item in prepared.plan.challenge.upstream],
                    prepared.imports,
                    prepared.keys,
                )
                given: dict[str, set[str]] = {}
                for index, hit in used:
                    if key := chain.keys[index]:
                        given.setdefault(key, set()).add(hit.sha256)
                self.audit(prepared, chain, Path(directory), given)
        except (SandboxError, RefusedError, OSError, ValueError, KeyError):
            LOG.warning("an audit of the compiled-module cache could not finish", exc_info=True)
        finally:
            cache.auditing.release()

    def audit(
        self, prepared: Prepared, chain: Chain, root: Path, used: Mapping[str, Collection[str]]
    ) -> list[str]:
        """Compile every keyed module of `chain` afresh, each against the fresh files of its
        imports, and compare each with its entry and with what the run was given. Returns the
        keys that differed. An entry that is gone is not a difference."""
        cache, plan = self._cache, prepared.plan
        if cache is None:
            return []
        copies = []
        for index in range(len(chain.modules)):
            target = root / trusted_name(index)
            shutil.copyfile(prepared.observed.files[trusted_name(index)].path, target)
            copies.append(target)
        until = time.monotonic() + AUDIT_SECONDS
        compiled: dict[int, Path] = {}
        for index, key in enumerate(chain.keys):
            if key is None or any(i not in compiled for i in _closure(chain.imports, index)):
                continue
            seconds = int(min(plan.verify_seconds, until - time.monotonic()))
            if seconds < MIN_COMPILE_SECONDS:
                break
            try:
                _, made = self._compile_one(chain, index, copies, compiled, root, seconds)
            except (SandboxError, RefusedError):
                LOG.warning("%s was not audited", chain.modules[index], exc_info=True)
                continue
            if made is not None:
                compiled[index] = made
        fresh = {key: path for i, path in compiled.items() if (key := chain.keys[i])}
        return cache.audit(fresh, used)

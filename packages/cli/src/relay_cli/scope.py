"""Write `attachments/scoping.json` from a proof document and the handoff it describes."""

import contextlib
import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import cast, get_args

from relay_cli.options import prepare_command
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.bundle import ATTACHMENTS_DIR, INDEX_FILE, RUN_FILE, BundleFile, BundleIndex
from relay_domain.hashing import manifest_hash
from relay_domain.loading import explain, load_json, load_yaml
from relay_domain.manifest import RunManifest, Task
from relay_domain.proof import (
    SCOPING_CAUTION_VERSION,
    SCOPING_FAKES_VERSION,
    SCOPING_FILE,
    SCOPING_MAX_BYTES,
    SCOPING_REFACTOR_VERSION,
    SCOPING_SCHEMA_VERSION,
    TIERS,
    ChosenBy,
    ProofDocument,
    ScopedCheck,
    ScopedTask,
    ScopingRecord,
    cautioned,
    coverage,
    held_out_digests,
)

PROOF_MAX_BYTES = 4 << 20
CHOICES = get_args(ChosenBy)
DEFAULT_CHOICE: ChosenBy = "default"


@dataclass
class Scoped:
    problems: list[str] = field(default_factory=list)
    notice: str | None = None
    path: Path | None = None


def parse_choices(items: list[str]) -> tuple[ChosenBy, dict[str, ChosenBy], list[str]]:
    """The handoff-wide choice and any per-task `TASK=choice` overrides."""
    whole: list[ChosenBy] = []
    per_task: dict[str, ChosenBy] = {}
    problems: list[str] = []
    for item in items:
        name, found, choice = item.rpartition("=")
        if choice not in CHOICES:
            problems.append(f"--chosen-by {item}: the choices are {', '.join(CHOICES)}")
        elif not found:
            whole.append(cast(ChosenBy, choice))
        elif name in per_task:
            problems.append(f"--chosen-by names the task {name} more than once")
        else:
            per_task[name] = cast(ChosenBy, choice)
    if len(whole) > 1:
        problems.append("--chosen-by names the whole handoff more than once")
    return (whole[0] if whole else DEFAULT_CHOICE), per_task, problems


def _read_proof(path: Path) -> tuple[ProofDocument | None, str | None]:
    """The proof in `path`, read as a regular file and never past the limit."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None, f"{path} is not a regular file"
            data = handle.read(PROOF_MAX_BYTES + 1)
        if len(data) > PROOF_MAX_BYTES:
            return None, f"{path} is larger than {PROOF_MAX_BYTES >> 20} MiB"
        return ProofDocument.model_validate(load_json(data.decode("utf-8"))), None
    except (OSError, ValueError) as error:
        return None, f"{path}: {explain(error)}"


def _plain(directory: Path, relative: str) -> Path:
    """`relative` inside `directory`, reached through no symlink."""
    found = directory
    for part in PurePosixPath(relative).parts:
        found = found / part
        if found.is_symlink():
            raise OSError(f"{relative} goes through a symlink")
    return found


def read_handoff(
    directory: Path,
) -> tuple[RunManifest | None, AcceptanceManifest | None, str, list[str]]:
    try:
        manifest = RunManifest.model_validate(
            load_yaml(_plain(directory, RUN_FILE).read_text(encoding="utf-8"))
        )
        raw = _plain(directory, manifest.acceptance.checks_manifest).read_bytes()
        acceptance = AcceptanceManifest.model_validate(load_json(raw.decode("utf-8")))
    except (OSError, ValueError) as error:
        return None, None, "", [f"{directory}: {explain(error)}"]
    return manifest, acceptance, hashlib.sha256(raw).hexdigest(), []


def _indexed(directory: Path) -> tuple[BundleFile, ...]:
    """The files `prepare` listed, none when it has not run."""
    try:
        text = _plain(directory, INDEX_FILE).read_text(encoding="utf-8")
        return BundleIndex.model_validate(load_json(text)).files
    except (OSError, ValueError):
        return ()


def _mismatches(
    proof: ProofDocument,
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    acceptance_sha256: str,
    files: tuple[BundleFile, ...],
    prepare: str,
) -> list[str]:
    problems = [
        f"the proof is for {what} {theirs}, but the handoff has {ours}"
        for what, theirs, ours in (
            ("commit", proof.commit, manifest.source.commit),
            ("acceptance.json sha256", proof.acceptance_sha256, acceptance_sha256),
            ("manifest hash", proof.manifest_sha256, manifest_hash(manifest)),
        )
        if theirs != ours
    ]
    if proof.held_out_sha256 != held_out_digests(acceptance, files):
        problems.append(
            f"the proof's held-out files are not the ones bundle.json lists; run {prepare}, then prove"
        )
    proved = [(task.id, tuple(sorted(check.id for check in task.checks))) for task in proof.tasks]
    if sorted(proved) != sorted(coverage(manifest)):
        problems.append("the proof does not cover the tasks and checks of the handoff")
    return problems


def _task(task: Task, proof: ProofDocument, chosen: ChosenBy) -> ScopedTask:
    proved = next(item for item in proof.tasks if item.id == task.id)
    return ScopedTask(
        id=task.id,
        kind=task.kind,
        tier=TIERS.get(task.route_policy),
        route_policy=task.route_policy,
        model_budget_usd=task.model_budget_usd,
        chosen_by=chosen,
        strength=proved.strength,
        strength_reason=proved.strength_reason,
        fakes=proved.fakes,
        refactor=proved.refactor,
        checks=tuple(
            ScopedCheck(
                id=check.id,
                kind=check.kind,
                classification=check.classification,
                strength=check.strength,
                guard=check.guard,
                exit_status=check.exit_status,
                caution=check.caution,
                rejects=check.rejects,
            )
            for check in proved.checks
        ),
    )


def write_attachment(directory: Path, relative: str, data: bytes) -> Path:
    """`data` as the file `relative` in the bundle's attachments, replaced whole or not at all."""
    folder = directory / ATTACHMENTS_DIR
    target = directory / relative
    if folder.is_symlink() or target.is_symlink():
        raise OSError(f"{ATTACHMENTS_DIR} and {relative} must not be symlinks")
    folder.mkdir(exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".attachment-", dir=directory)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(name, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    return target


def _dumped(record: ScopingRecord) -> str:
    """The record as JSON, without a `rejects` that older readers would refuse."""
    found = record.model_dump(mode="json")
    for task in found["tasks"]:
        if task["fakes"] is None:
            del task["fakes"]
        for check in task["checks"]:
            if check["rejects"] is None:
                del check["rejects"]
    return json.dumps(found, indent=2, ensure_ascii=False)


def scope(
    directory: Path, proof_path: Path, choices: list[str], allow_unproven: bool = False
) -> Scoped:
    """Check that the proof describes `directory` as it is now, then write the scoping record."""
    result = Scoped()
    chosen, per_task, result.problems = parse_choices(choices)
    proof, why = _read_proof(proof_path)
    if why is not None:
        result.problems.append(why)
    manifest, acceptance, acceptance_sha256, faults = read_handoff(directory)
    result.problems += faults
    if proof is None or manifest is None or acceptance is None:
        return result
    files = _indexed(directory)
    result.problems += _mismatches(
        proof, manifest, acceptance, acceptance_sha256, files, prepare_command(directory, None)
    )
    known = {task.id for task in manifest.tasks}
    result.problems += [
        f"--chosen-by names the unknown task {name}" for name in sorted(set(per_task) - known)
    ]
    open_tasks = [task.id for task in proof.tasks if not all(check.ok for check in task.checks)]
    if not proof.proven:
        listing = ", ".join(open_tasks)
        if not allow_unproven:
            result.problems.append(
                f"the proof does not prove the handoff (tasks {listing}); "
                "fix them, or pass --allow-unproven to record it anyway"
            )
        else:
            result.notice = f"recording a handoff that is not proven; unproven tasks: {listing}"
    if result.problems:
        return result
    tasks = tuple(_task(task, proof, per_task.get(task.id, chosen)) for task in manifest.tasks)
    newer = any(
        cautioned(check.classification, check.caution) for task in tasks for check in task.checks
    )
    fakes = any(task.fakes is not None for task in tasks) or any(
        check.rejects is not None for task in tasks for check in task.checks
    )
    record = ScopingRecord(
        schema_version=SCOPING_REFACTOR_VERSION
        if any(task.refactor for task in tasks)
        else SCOPING_FAKES_VERSION
        if fakes
        else SCOPING_CAUTION_VERSION
        if newer
        else SCOPING_SCHEMA_VERSION,
        commit=proof.commit,
        acceptance_sha256=proof.acceptance_sha256,
        manifest_sha256=proof.manifest_sha256,
        proven=proof.proven,
        tasks=tasks,
    )
    data = (_dumped(record) + "\n").encode()
    if len(data) > SCOPING_MAX_BYTES:
        result.problems.append(
            f"the scoping record is {len(data)} bytes, over the {SCOPING_MAX_BYTES} byte limit"
        )
        return result
    result.path = write_attachment(directory, SCOPING_FILE, data)
    return result

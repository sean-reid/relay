"""Write `attachments/scoping.json` from a proof document and the handoff it describes."""

import contextlib
import hashlib
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast, get_args

from relay_domain.acceptance import AcceptanceManifest
from relay_domain.bundle import ATTACHMENTS_DIR
from relay_domain.hashing import manifest_hash
from relay_domain.loading import explain, load_json, load_yaml
from relay_domain.manifest import RunManifest, Task
from relay_domain.proof import (
    SCOPING_FILE,
    SCOPING_MAX_BYTES,
    SCOPING_SCHEMA_VERSION,
    TIERS,
    ChosenBy,
    ProofDocument,
    ScopedCheck,
    ScopedTask,
    ScopingRecord,
)

PROOF_MAX_BYTES = 4 << 20
CHOICES = get_args(ChosenBy)
DEFAULT_CHOICE: ChosenBy = "default"


@dataclass
class Scoped:
    problems: list[str] = field(default_factory=list)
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
        elif found:
            per_task[name] = cast(ChosenBy, choice)
        else:
            whole.append(cast(ChosenBy, choice))
    if len(whole) > 1:
        problems.append("--chosen-by names the whole handoff more than once")
    return (whole[0] if whole else DEFAULT_CHOICE), per_task, problems


def _read_proof(path: Path) -> tuple[ProofDocument | None, str | None]:
    try:
        if path.stat().st_size > PROOF_MAX_BYTES:
            return None, f"{path} is larger than {PROOF_MAX_BYTES >> 20} MiB"
        return ProofDocument.model_validate(load_json(path.read_text(encoding="utf-8"))), None
    except (OSError, ValueError) as error:
        return None, f"{path}: {explain(error)}"


def _read_handoff(directory: Path) -> tuple[RunManifest | None, str, list[str]]:
    try:
        manifest = RunManifest.model_validate(
            load_yaml((directory / "run.yaml").read_text(encoding="utf-8"))
        )
        raw = (directory / manifest.acceptance.checks_manifest).read_bytes()
        AcceptanceManifest.model_validate(load_json(raw.decode("utf-8")))
    except (OSError, ValueError) as error:
        return None, "", [f"{directory}: {explain(error)}"]
    return manifest, hashlib.sha256(raw).hexdigest(), []


def _mismatches(proof: ProofDocument, manifest: RunManifest, acceptance_sha256: str) -> list[str]:
    problems = [
        f"the proof is for {what} {theirs}, but the handoff has {ours}"
        for what, theirs, ours in (
            ("commit", proof.commit, manifest.source.commit),
            ("acceptance.json sha256", proof.acceptance_sha256, acceptance_sha256),
            ("manifest hash", proof.manifest_sha256, manifest_hash(manifest)),
        )
        if theirs != ours
    ]
    proved = {task.id: {check.id for check in task.checks} for task in proof.tasks}
    wanted = {task.id: set(task.acceptance_checks) for task in manifest.tasks}
    if proved != wanted:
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
        checks=tuple(
            ScopedCheck(
                id=check.id,
                kind=check.kind,
                classification=check.classification,
                strength=check.strength,
                guard=check.guard,
                exit_status=check.exit_status,
                caution=check.caution,
            )
            for check in proved.checks
        ),
    )


def _write(directory: Path, data: bytes) -> Path:
    folder = directory / ATTACHMENTS_DIR
    target = directory / SCOPING_FILE
    if folder.is_symlink() or target.is_symlink():
        raise OSError(f"{ATTACHMENTS_DIR} and {SCOPING_FILE} must not be symlinks")
    folder.mkdir(exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".scoping-", dir=directory)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(name, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    return target


def scope(directory: Path, proof_path: Path, choices: list[str]) -> Scoped:
    """Check that the proof describes `directory` as it is now, then write the scoping record."""
    result = Scoped()
    chosen, per_task, result.problems = parse_choices(choices)
    proof, why = _read_proof(proof_path)
    if why is not None:
        result.problems.append(why)
    manifest, acceptance_sha256, faults = _read_handoff(directory)
    result.problems += faults
    if proof is None or manifest is None:
        return result
    result.problems += _mismatches(proof, manifest, acceptance_sha256)
    known = {task.id for task in manifest.tasks}
    result.problems += [
        f"--chosen-by names the unknown task {name}" for name in sorted(set(per_task) - known)
    ]
    if result.problems:
        return result
    record = ScopingRecord(
        schema_version=SCOPING_SCHEMA_VERSION,
        commit=proof.commit,
        acceptance_sha256=proof.acceptance_sha256,
        manifest_sha256=proof.manifest_sha256,
        proven=proof.proven,
        tasks=tuple(_task(task, proof, per_task.get(task.id, chosen)) for task in manifest.tasks),
    )
    data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > SCOPING_MAX_BYTES:
        result.problems.append(
            f"the scoping record is {len(data)} bytes, over the {SCOPING_MAX_BYTES} byte limit"
        )
        return result
    result.path = _write(directory, data)
    return result

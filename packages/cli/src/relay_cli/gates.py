"""What a submit needs approved first: a ceiling over the approval line, a handoff not proven."""

from collections.abc import Collection, Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from relay_cli.approval import RUN_APPROVAL_USD, over_line
from relay_cli.bundle_read import verify
from relay_cli.options import prepare_command
from relay_domain.bundle import RUN_FILE, BundleIndex
from relay_domain.carry import CARRY_FILE, CarryRecord, carry_problems, open_ceiling_usd
from relay_domain.commandline import relay_command
from relay_domain.estimate import ESTIMATE_FILE, EstimateRecord, estimate_problems
from relay_domain.handoff_notes import NOTES_FILE, AttachedNotes, narrow_digest
from relay_domain.loading import explain, load_json, load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.proof import (
    SCOPING_FILE,
    ScopedCheck,
    ScopingRecord,
    Strength,
    scoping_problems,
)
from relay_domain.text import shown
from relay_domain.vetting import VETTING_FILE, VettingRecord, vetting_problems
from relay_store.records import MIN_PREFIX

APPROVE_FLAG = "--approve-ceiling"
UNPROVEN_FLAG = "--allow-unproven"
LATER_FLAG = "--publish-later"
WHY = {
    "passes": "passes on the pinned commit, so it shows nothing is missing",
    "wrong_reason": "fails, but not for the missing work",
    "not_executed": "did not run",
}


def gross_ceiling(
    manifest: RunManifest,
    carried: Collection[str] = (),
    shares: Mapping[str, Decimal] | None = None,
) -> Decimal:
    """The most the run can cost: its total plus the escalation pool and the breaker's budget,
    less the budgets of the tasks it carries, which never run. `shares` holds the budget of each
    carried sub-task of a split task."""
    return open_ceiling_usd(manifest, set(carried), shares)


def read_scoping(
    kept: dict[str, bytes], manifest: RunManifest, acceptance_sha256: str, listed: bool = False
) -> tuple[ScopingRecord | None, dict[str, Any]]:
    """The scoping record when it describes this handoff, and how the screen reports it.

    A record the index lists but that was too large to keep is not absent.
    """
    data = kept.get(SCOPING_FILE)
    if data is None and listed:
        return None, {"state": "other_handoff", "reasons": [f"{SCOPING_FILE} is too large to read"]}
    if data is None:
        return None, {"state": "absent", "reasons": []}
    faults = scoping_problems(data, manifest, acceptance_sha256)
    if not faults:
        try:
            record = ScopingRecord.model_validate(load_json(data.decode("utf-8")))
            return record, {"state": "current", "reasons": []}
        except ValueError as error:
            faults = [f"{SCOPING_FILE}: {explain(error)}"]
    return None, {"state": "other_handoff", "reasons": [shown(item) for item in faults]}


def read_vetting(
    kept: dict[str, bytes], manifest: RunManifest, acceptance_sha256: str, listed: bool = False
) -> tuple[VettingRecord | None, dict[str, Any]]:
    """The vetting record when it describes this handoff, and how the screen reports it."""
    data = kept.get(VETTING_FILE)
    if data is None and listed:
        return None, {"state": "stale", "reasons": [f"{VETTING_FILE} is too large to read"]}
    if data is None:
        return None, {"state": "absent", "reasons": []}
    faults = vetting_problems(data, manifest, acceptance_sha256)
    if not faults:
        try:
            record = VettingRecord.model_validate(load_json(data.decode("utf-8")))
            return record, {"state": "current", "reasons": []}
        except ValueError as error:
            faults = [f"{VETTING_FILE}: {explain(error)}"]
    return None, {"state": "stale", "reasons": [shown(item) for item in faults]}


def read_estimate(
    kept: dict[str, bytes], manifest: RunManifest, acceptance_sha256: str, listed: bool = False
) -> tuple[EstimateRecord | None, dict[str, Any]]:
    """The estimate when it describes this handoff, and how the screen reports it."""
    data = kept.get(ESTIMATE_FILE)
    if data is None and listed:
        return None, {"state": "stale", "reasons": [f"{ESTIMATE_FILE} is too large to read"]}
    if data is None:
        return None, {"state": "absent", "reasons": []}
    faults = estimate_problems(data, manifest, acceptance_sha256)
    if not faults:
        try:
            record = EstimateRecord.model_validate(load_json(data.decode("utf-8")))
            return record, {"state": "current", "reasons": []}
        except ValueError as error:
            faults = [f"{ESTIMATE_FILE}: {explain(error)}"]
    return None, {"state": "stale", "reasons": [shown(item) for item in faults]}


def _protected_digest(kept: dict[str, bytes]) -> str:
    """The hash of the protected paths the bundle's notes add; the bundle's checks have caught a
    notes record that does not load."""
    data = kept.get(NOTES_FILE)
    try:
        record = None if data is None else AttachedNotes.model_validate(load_json(data.decode()))
    except ValueError:
        record = None
    return narrow_digest(record)


def read_carry(
    kept: dict[str, bytes], manifest: RunManifest, acceptance_sha256: str, listed: bool = False
) -> tuple[CarryRecord | None, dict[str, Any]]:
    """The carry record when it describes this handoff, and how the screen reports it."""
    data = kept.get(CARRY_FILE)
    if data is None and listed:
        return None, {"state": "stale", "reasons": [f"{CARRY_FILE} is too large to read"]}
    if data is None:
        return None, {"state": "absent", "reasons": []}
    faults = carry_problems(data, manifest, acceptance_sha256, _protected_digest(kept))
    if not faults:
        try:
            return CarryRecord.model_validate(load_json(data.decode("utf-8"))), {
                "state": "current",
                "reasons": [],
            }
        except ValueError as error:
            faults = [f"{CARRY_FILE}: {explain(error)}"]
    return None, {"state": "stale", "reasons": [shown(item) for item in faults]}


def _names(run_id: str, reference: str) -> bool:
    """Whether `reference` is `run_id` or a prefix of it long enough to name one run."""
    return run_id == reference or (len(reference) >= MIN_PREFIX and run_id.startswith(reference))


def carry_gate(record: CarryRecord | None, from_run: str | None) -> list[str]:
    """Why a submit asked to carry from `from_run` has no carry record of that run."""
    if from_run is not None and record is not None and _names(record.from_run, from_run):
        return []
    if from_run is None:
        return []
    held = f"it carries from run {record.from_run}" if record else "it has no carry record"
    return [
        f"--from-run {shown(from_run)}: {held}; run {relay_command('prepare')} --from-run again"
    ]


def _why(check: ScopedCheck) -> str:
    if check.rejects is not None and check.rejects.accepted:
        return f"check {check.id} passes with {check.rejects.accepted[0]} laid over the code"
    return f"check {check.id} {WHY.get(check.classification, check.classification)}"


def unproven_tasks(record: ScopingRecord | None) -> dict[str, str]:
    """Each task of a record that did not prove the handoff, with why, from the record alone."""
    if record is None or record.proven:
        return {}
    found: dict[str, str] = {}
    for task in record.tasks:
        reasons = [_why(check) for check in task.checks if check.strength is Strength.UNPROVEN]
        if reasons:
            found[task.id] = "; ".join(reasons)
    return found


def _amount(text: str) -> Decimal | None:
    try:
        value = Decimal(text.strip().removeprefix("$"))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def approval_problems(ceiling: Decimal, approved: str | None) -> list[str]:
    figure = f"the gross ceiling is ${ceiling}"
    pass_it = f"pass {APPROVE_FLAG} {ceiling}"
    if approved is None:
        if over_line(ceiling):
            return [
                f"{figure}, over the ${RUN_APPROVAL_USD} approval line; "
                f"to approve it, add {APPROVE_FLAG} {ceiling}"
            ]
        return []
    given = _amount(approved)
    typed = f"{APPROVE_FLAG} {shown(approved)}"
    if given is None:
        return [f"{typed} is not an amount; {figure}; {pass_it}"]
    if given != ceiling:
        return [f"{typed} does not match: {figure}, you approved ${given}; {pass_it}"]
    return []


def proof_problems(record: ScopingRecord | None, allowed: bool) -> list[str]:
    if allowed or record is None or record.proven:
        return []
    tasks = ", ".join(unproven_tasks(record)) or "none named"
    return [
        f"the scoping record says the proof did not prove this handoff (unproven tasks: {tasks}); "
        f"to submit it anyway, add {UNPROVEN_FLAG}"
    ]


def flags(ceiling: Decimal, record: ScopingRecord | None) -> str:
    """The flags a submit of this handoff needs, each with a leading space."""
    out = f" {APPROVE_FLAG} {ceiling}" if over_line(ceiling) else ""
    if record is not None and not record.proven:
        out += f" {UNPROVEN_FLAG}"
    return out


def gate_problems(
    directory: Path,
    index: BundleIndex,
    approved: str | None,
    allow_unproven: bool,
    from_run: str | None = None,
) -> list[str]:
    """Why a submit of this directory is refused, decided on the bytes the index lists.

    A directory that no longer matches its index, or a scoping record that does not describe
    this handoff, is refused: there is nothing trustworthy to decide on.
    """
    again = f"run {prepare_command(directory, None)} again"
    kept, reasons = verify(directory, index)
    if reasons:
        return [f"the directory changed since prepare: {shown(item)}; {again}" for item in reasons]
    try:
        manifest = RunManifest.model_validate(load_yaml(kept[RUN_FILE].decode("utf-8")))
        checks = manifest.acceptance.checks_manifest
        digest = next(entry.sha256 for entry in index.files if entry.path == checks)
    except (KeyError, StopIteration, ValueError) as error:
        return [f"{RUN_FILE}: {explain(error)}; {again}"]
    listed = any(entry.path == SCOPING_FILE for entry in index.files)
    record, found = read_scoping(kept, manifest, digest, listed)
    if found["state"] == "other_handoff":
        return [
            f"the scoping record does not describe this handoff: {item}"
            for item in found["reasons"]
        ]
    carry, found = read_carry(
        kept, manifest, digest, any(entry.path == CARRY_FILE for entry in index.files)
    )
    if found["state"] == "stale":
        return [
            f"the carry record does not describe this handoff: {item}" for item in found["reasons"]
        ]
    carried = [item.id for item in carry.every_carried()] if carry else ()
    return [
        *carry_gate(carry, from_run),
        *approval_problems(
            gross_ceiling(manifest, carried, carry.shares() if carry else None), approved
        ),
        *proof_problems(record, allow_unproven),
    ]

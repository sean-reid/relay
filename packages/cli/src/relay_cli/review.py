"""What an owner agrees to by submitting a prepared handoff, as one data structure."""

import json
import shlex
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from relay_cli import sentences
from relay_cli.approval import RUN_APPROVAL_USD, over_line
from relay_cli.authoring import read_plain
from relay_cli.bundle_read import plain, read_text, verify
from relay_cli.gates import (
    LATER_FLAG,
    carry_gate,
    flags,
    gross_ceiling,
    read_carry,
    read_estimate,
    read_scoping,
    read_vetting,
    unproven_tasks,
)
from relay_cli.init_files import tracked_file
from relay_cli.prepare import (
    acceptance_warnings,
    added_files,
    escalation_money,
    manifest_warnings,
)
from relay_cli.publishable import Answer
from relay_cli.repository import branch_findings, repository_problems
from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckDefinition
from relay_domain.authoring import (
    AUTHORING_FILE,
    AUTHORING_STATE_FILE,
    authoring_data,
    read_authoring,
    read_state,
)
from relay_domain.bundle import (
    DECISIONS_FILE,
    INDEX_FILE,
    SOURCE_FILE,
    BundleIndex,
    Decision,
    DecisionStatus,
    SourceRecord,
    parse_decisions,
)
from relay_domain.carry import CARRY_FILE, CarryRecord
from relay_domain.commandline import relay_command
from relay_domain.estimate import ESTIMATE_FILE, EstimateRecord, estimate_data
from relay_domain.handoff_notes import NOTES_FILE, AttachedNotes, protect
from relay_domain.loading import explain, load_json
from relay_domain.manifest import (
    Escalation,
    RunManifest,
    Task,
    TaskKind,
    publishes_automatically,
)
from relay_domain.money import format_usd
from relay_domain.proof import SCOPING_FILE, TIERS, ScopedTask, Strength
from relay_domain.routes import CODE_TIERS, can_escalate
from relay_domain.text import shown
from relay_domain.vetting import VETTING_FILE, ProofAttempt, StatementAttack, VettingRecord
from relay_domain.vetting import flags as vetting_flags
from relay_domain.vetting_mutate import MutatedTask, Omitted, mutate_flags
from relay_domain.vetting_wrong import WrongCheck, WrongTask, wrong_flags
from relay_publish.pulltext import rendered_description, rendered_title
from relay_store.gitio import GitError, text
from relay_store.verify import input_problems

SCHEMA_VERSION = "1.0"
PREFLIGHT_FILE = "preflight.json"
UNPROVEN = (Strength.WEAK.value, Strength.UNPROVEN.value)
ADVICE = "routing advice, when recorded, does not change the tier"
PROVE_STEPS = (
    f"{relay_command('prove')} {{dir}} --json > proof.json",
    f"{relay_command('scope')} {{dir}} --proof proof.json",
)
BRIEF_PREFIX = 12


def _head_problem(record: SourceRecord, repo: Path) -> str | None:
    try:
        head = text(repo, "rev-parse", "HEAD")
    except GitError as error:
        return f"could not compare with the repository: {explain(error)}"
    if head != record.base_commit:
        return f"the repository is at {head}, the bundle was prepared at {record.base_commit}"
    return None


def _preflight(directory: Path, index: BundleIndex) -> tuple[list[str], list[str]]:
    """The warnings only `prepare` can know, when its report describes this bundle."""
    try:
        found = json.loads(read_text(directory / PREFLIGHT_FILE))
        bundle = found["bundle"]
        warnings = found["warnings"]
        ok = found["ready"] is True and bundle["content_sha256"] == index.content_sha256
        ok = ok and isinstance(warnings, list) and all(isinstance(item, str) for item in warnings)
    except (OSError, ValueError, KeyError, TypeError):
        ok, warnings = False, []
    if not ok:
        return [], [f"{PREFLIGHT_FILE} does not describe this bundle"]
    return warnings, []


def _loose_decisions(directory: Path) -> list[dict[str, str]]:
    """Open decisions in `decisions.jsonl` as the file stands, for a directory not current."""
    try:
        found, _ = parse_decisions(read_text(directory / DECISIONS_FILE))
    except (OSError, ValueError):
        return []
    return _open(found)


def _open(decisions: list[Decision] | tuple[Decision, ...]) -> list[dict[str, str]]:
    return [
        {"id": item.id, "summary": shown(item.summary)}
        for item in decisions
        if item.status is DecisionStatus.OPEN
    ]


def _not_current(directory: Path, reasons: list[str]) -> dict[str, Any]:
    reported: list[str] = []
    try:
        found = json.loads(read_text(directory / PREFLIGHT_FILE))
        reported = [str(item) for item in found.get("problems", [])]
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "not_current",
        "exit_code": 2,
        "reasons": [shown(item) for item in reasons],
        "open_decisions": _loose_decisions(directory),
        "prepare_problems": [shown(item) for item in reported],
    }


def _tier(task: Task) -> dict[str, Any] | None:
    for tier in CODE_TIERS:
        if TIERS[tier.policy] == TIERS.get(task.route_policy):
            return {"name": TIERS[tier.policy], "max_turns": tier.max_turns}
    return None


def _reported_failure(found: CheckDefinition | None, item: Any) -> str | None:
    if not (found and found.expected_failure):
        return None
    return "reproduced" if item and item.classification == "fails" else "not proven"


def _wrong_check(found: WrongCheck | None) -> dict[str, Any] | None:
    if found is None:
        return None
    return {
        "summary": found.rejects.summary,
        "weak": not found.guard and bool(found.rejects.accepted),
    }


def _wrong(found: WrongTask | None, base: str) -> dict[str, Any] | None:
    """What the wrong implementations a cheap model wrote showed about a task, None when none
    were tried."""
    if found is None:
        return None
    made = [item for item in found.implementations if item.made]
    return {
        "made": len(made),
        "rejected": sum(item.verdict == "rejected" for item in made),
        "reading": "unproven" if found.unproven else "weak" if found.weak else None,
        "stopped": found.stopped,
        "spent_usd": str(found.spent_usd),
        "estimated": found.estimated,
        "flags": [shown(line) for line in wrong_flags(found, base)],
        "read": [
            {
                "label": item.label,
                "claim": shown(item.claim),
                "diff": shown(f"{base}/{item.diff}" if item.diff else ""),
            }
            for item in found.read
        ],
    }


def _mutated(
    found: MutatedTask | None, base: str, left_out: Omitted | None = None
) -> dict[str, Any] | None:
    """What single edits to the reference showed about a task, None when none were tried and
    none were left out."""
    if found is None and left_out is None:
        return None
    if found is None:
        return {"omitted": shown(left_out.reason if left_out else "")}
    return {
        "omitted": None,
        "reference": shown(found.reference),
        "counted": list(found.counted),
        "model": shown(found.model),
        "made": len(found.mutations),
        "rejected": found.count("rejected"),
        "survived": found.count("survived"),
        "did_not_build": found.count("did_not_build"),
        "timed_out": found.count("timed_out"),
        "errored": found.count("errored"),
        "cut": found.cut,
        "spent_usd": str(found.spent_usd),
        "ignored": list(found.ignored),
        "flags": [shown(line) for line in mutate_flags(found, base)],
        "unquoted": [shown(quote) for quote in found.unquoted],
        "patches": [
            {"label": item.label, "patch": shown(item.patch or ""), "cut": item.patch_cut}
            for item in found.survivors
            if item.patch
        ],
    }


def _check(
    check_id: str,
    kinds: dict[str, CheckDefinition],
    item: Any,
    wrong: WrongCheck | None = None,
) -> dict[str, Any]:
    found = kinds.get(check_id)
    argv = [shown(part) for part in found.argv] if found else []
    return {
        "id": check_id,
        "kind": found.adapter.value if found else "unknown",
        "classification": item.classification if item else None,
        "strength": item.strength.value if item else None,
        "caution": shown(item.caution) if item and item.caution else None,
        "rejects": item.rejects.summary if item and item.rejects else None,
        "wrong": _wrong_check(wrong),
        "command": shlex.join(argv) if argv else None,
        "held_out": bool(found and found.held_out),
        "guard": bool(item.guard if item else found and found.regression_guard),
        "reported_failure": _reported_failure(found, item),
        "timeout_seconds": found.timeout_seconds if found else None,
    }


def _task(
    task: Task,
    attempts: int,
    found: ScopedTask | None,
    kinds: dict[str, CheckDefinition],
    unproven: str | None,
    escalation: Escalation | None = None,
    wrong: WrongTask | None = None,
    base: str = "",
    mutated: MutatedTask | None = None,
    left_out: Omitted | None = None,
    snapshot_lines: int | None = None,
) -> dict[str, Any]:
    proved = {check.id: check for check in found.checks} if found else {}
    tried = {check.id: check for check in wrong.checks} if wrong else {}
    checks = [
        _check(check_id, kinds, proved.get(check_id), tried.get(check_id))
        for check_id in task.acceptance_checks
    ]
    protected = {
        path for check_id in task.acceptance_checks for path in _protected(kinds, check_id)
    }
    data: dict[str, Any] = {
        "id": task.id,
        "kind": task.kind.value,
        "goal": shown(task.goal),
        "depends_on": list(task.depends_on),
        "writable_paths": [shown(path) for path in task.writable_paths],
        "protected_paths": sorted(shown(path) for path in protected),
        "environment": task.environment,
        "route_policy": task.route_policy,
        "tier": _tier(task),
        "chosen_by": found.chosen_by if found else None,
        "model_budget_usd": str(task.model_budget_usd),
        "attempts_allowed": attempts,
        "strength": Strength.UNPROVEN.value
        if unproven
        else found.strength.value
        if found
        else None,
        "strength_reason": unproven or (found.strength_reason if found else None),
        "fakes": shown(found.fakes) if found and found.fakes else None,
        "wrong": _wrong(wrong, base),
        "mutated": _mutated(mutated, base, left_out),
        "unproven": unproven is not None,
        "refactor": task.refactor,
        "change": task.change,
        "snapshot_lines": snapshot_lines,
        "guards": sum(1 for item in checks if item["strength"] == Strength.GUARD.value),
        "checks": checks,
    }
    if escalation is not None and can_escalate(task.route_policy, escalation.to):
        data["escalation"] = {"to": escalation.to, "max_attempts": escalation.max_attempts}
    return data


def _snapshot_lines(
    task: Task, kinds: dict[str, CheckDefinition], kept: dict[str, bytes], repo: Path | None
) -> int | None:
    """The lines a change task's expected diffs add or remove, or None when one cannot be read:
    a held-out diff is read from the bundle, any other from the commit."""
    total = 0
    for check_id in task.acceptance_checks:
        found = kinds.get(check_id)
        if found is None or found.adapter is not CheckAdapter.SNAPSHOT:
            continue
        path = found.expected_diff or ""
        if found.held_out:
            data = kept.get(f"{found.held_out}/{path}")
        else:
            data = None if repo is None else tracked_file(repo, path)
        if data is None:
            return None
        total += sum(
            1
            for line in data.decode("utf-8", "replace").splitlines()
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
        )
    return total


def _protected(kinds: dict[str, CheckDefinition], check_id: str) -> tuple[str, ...]:
    found = kinds.get(check_id)
    return found.protected_paths if found else ()


def _estimate(record: EstimateRecord | None, state: dict[str, Any]) -> dict[str, Any]:
    """What past runs say the tasks cost, beside the budgets that bound them, and the chance each
    has of passing when one was asked for."""
    if record is None:
        return {
            **state,
            "min_history": None,
            "runs_read": None,
            "as_of": None,
            "advice": None,
            "advice_note": None,
            "tasks": [],
        }
    return {**state, **estimate_data(record)}


def _sent_to_service(
    manifest: RunManifest,
    destination: dict[str, Any] | None,
    estimate: EstimateRecord | None,
) -> bool | None:
    """Whether a submit sends this handoff to the classification service, None when the install's
    settings are not known here. A local store and a run of documentation alone send nothing."""
    if destination is not None and destination["kind"] != "api":
        return False
    if all(task.kind is TaskKind.DOCUMENTATION for task in manifest.tasks):
        return False
    if destination is None or estimate is None or estimate.advice_host != destination["host"]:
        return None
    return estimate.advice_sends


def _spent(amount: Decimal | None) -> str | None:
    """What an earlier run spent, or None when it spent nothing or the amount is not known."""
    return format_usd(amount) if amount else None


def _carry(record: CarryRecord | None, state: dict[str, Any]) -> dict[str, Any]:
    """What the run takes over from an earlier one, what changed since, and what is new or was
    not accepted there."""
    spent = [
        item.spent_usd for item in (record.every_carried() if record else ()) if item.spent_usd
    ]
    total = sum(spent, Decimal(0))
    return {
        **state,
        "from_run": record.from_run if record else None,
        "spent_usd": _spent(total),
        "merge_untried": record.merge_untried if record else False,
        "carried": [
            {
                "id": item.id,
                "from_task": item.source.task_id,
                "from_run": item.source.run_id,
                "attempt": item.source.attempt_id,
                "commit": item.source.commit,
                "spent_usd": _spent(item.spent_usd),
            }
            for item in (record.every_carried() if record else ())
        ],
        "splits": [
            {
                "task": split.parent,
                "summary": shown(split.plan.summary),
                "sub_tasks": [
                    {"id": split.plan.task_id(sub), "goal": shown(sub.goal)}
                    for sub in split.plan.tasks
                ],
            }
            for split in (record.splits if record else ())
        ],
        "changed": [
            {"id": item.id, "reason": shown(item.reason)}
            for item in (record.every_open() if record else ())
            if item.changed
        ],
        "open": [
            {"id": item.id, "reason": shown(item.reason)}
            for item in (record.every_open() if record else ())
            if not item.changed
        ],
    }


def _authoring(kept: dict[str, bytes], directory: Path) -> dict[str, Any] | None:
    """What the checks cost to write, or None for a handoff prepared without a record. The time and
    the proofs scoped come from the state beside the bundle, which a copied bundle lacks."""
    data = kept.get(AUTHORING_FILE)
    record = None if data is None else read_authoring(data)
    if record is None:
        return None
    raw = read_plain(directory, AUTHORING_STATE_FILE)
    state = None if raw is None else read_state(raw)
    return authoring_data(record, state, datetime.now(UTC))


def _attached(kept: dict[str, bytes]) -> AttachedNotes | None:
    data = kept.get(NOTES_FILE)
    if data is None:
        return None
    return AttachedNotes.model_validate(load_json(data.decode("utf-8")))


def _notes(record: AttachedNotes | None) -> dict[str, Any]:
    """The active notes the run will use and how many proposed ones wait for the owner."""
    if record is None:
        return {
            "present": False,
            "repository": None,
            "active": [],
            "proposed": 0,
            "accept": None,
            "skipped": False,
        }
    return {
        "present": True,
        "repository": record.repository,
        "active": [
            {"id": item.id, "kind": item.kind.value, "text": shown(item.text)}
            for item in record.notes
        ],
        "proposed": record.proposed,
        "accept": f"{relay_command('notes')} {shown(record.repository)}",
        "skipped": record.skipped,
    }


def _attempt(found: ProofAttempt) -> dict[str, Any]:
    return {
        "outcome": found.outcome,
        "turns": found.turns,
        "proof_lines": found.proof_lines,
        "spent_usd": format_usd(found.spent_usd),
        "detail": shown(found.detail),
    }


def _attack(found: StatementAttack | None) -> dict[str, Any] | None:
    """What a cheap model made of a statement and of its negation, None when it was not tried."""
    if found is None:
        return None
    return {
        "reading": found.reading,
        "proof": _attempt(found.proof),
        "negation": _attempt(found.negation),
    }


def _vetting(record: VettingRecord | None, state: dict[str, Any]) -> dict[str, Any]:
    """Each requirement beside the checks that enforce it, and what the trace found wanting."""
    return {
        **state,
        "requirements_listed": record.requirements_listed if record else None,
        "flags": [shown(item) for item in vetting_flags(record, wrong=False)] if record else [],
        "uncovered": [
            {"id": item.id, "text": shown(item.text)}
            for item in (record.uncovered if record else ())
        ],
        "tasks": [
            {
                "id": task.id,
                "requirements": [
                    {
                        "id": item.id,
                        "text": shown(item.text),
                        "checks": [{"id": c.id, "held_out": c.held_out} for c in item.checks],
                    }
                    for item in task.requirements
                ],
                "untraced": [{"id": c.id, "held_out": c.held_out} for c in task.untraced],
            }
            for task in (record.tasks if record else ())
        ],
        "statements": [
            {
                "task": item.task,
                "source": None if item.source is None else shown(item.source),
                "statement": None if item.statement is None else shown(item.statement),
                "has_hypotheses": item.has_hypotheses,
                "evaluated": item.evaluated,
                "note": shown(item.note),
                "attack": _attack(item.attack),
                "instances": [
                    {
                        "args": shown(one.args),
                        "expect": one.expect,
                        "result": one.result,
                        "detail": shown(one.detail),
                        "disagrees": one.disagrees,
                    }
                    for one in item.instances
                ],
            }
            for item in (record.statements if record else ())
        ],
    }


def _money(
    manifest: RunManifest,
    estimate: dict[str, Any],
    carried: tuple[str, ...] = (),
    shares: Mapping[str, Decimal] | None = None,
) -> dict[str, Any]:
    budget = manifest.budget
    ceiling = gross_ceiling(manifest, carried, shares)
    money: dict[str, Any] = {
        "model_usd": str(budget.model_usd),
        "verification_reserve_usd": str(budget.verification_model_reserve_usd),
        "compute_usd": str(budget.compute_usd),
        "other_usd": str(budget.other_usd),
        "gross_ceiling_usd": str(ceiling),
        "approval_line_usd": str(RUN_APPROVAL_USD),
        "over_approval_line": over_line(ceiling),
        "estimate": estimate,
    }
    if pool := escalation_money(manifest):
        money["escalation"] = pool
    return money


def _choices(tasks: list[dict[str, Any]]) -> dict[str, int] | None:
    if not all(task["chosen_by"] for task in tasks):
        return None
    return {
        kind: sum(1 for t in tasks if t["chosen_by"] == kind)
        for kind in ("owner", "default", "advice")
    }


def _brief(manifest: RunManifest, index: BundleIndex, kept: dict[str, bytes]) -> dict[str, Any]:
    entry = next(item for item in index.files if item.path == manifest.brief)
    data = kept.get(entry.path)
    return {
        "path": shown(entry.path),
        "bytes": entry.size,
        "words": len(data.decode("utf-8", "replace").split()) if data is not None else None,
        "sha256_prefix": entry.sha256[:BRIEF_PREFIX],
    }


def _where(
    manifest: RunManifest,
    source: SourceRecord,
    index: BundleIndex,
    kept: dict[str, bytes],
    repo: Path | None,
    destination: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "project": manifest.project_id,
        "repository": manifest.source.repository,
        "target_branch": manifest.source.target_branch,
        "commit": source.commit,
        "checkpoint": source.checkpoint,
        "base_commit": source.base_commit,
        "content_sha256": index.content_sha256,
        "brief": _brief(manifest, index, kept),
        "captured": [shown(path) for path in source.captured_paths],
        "left_out": [shown(path) for path in source.excluded_paths],
        "head_compared": repo is not None,
        "destination": destination,
    }


def _build(
    directory: Path,
    repo: Path | None,
    destination: dict[str, Any] | None,
    from_run: str | None,
    may_publish: Callable[[str], Answer] | None,
) -> dict[str, Any]:
    try:
        index_path = plain(directory, INDEX_FILE)
    except ValueError:
        return _not_current(directory, [f"{directory} is not prepared: {INDEX_FILE} is missing"])
    try:
        index = BundleIndex.model_validate(load_json(read_text(index_path)))
    except (OSError, ValueError) as error:
        return _not_current(directory, [f"{INDEX_FILE}: {explain(error)}"])
    kept, reasons = verify(directory, index)
    if not reasons:
        reasons += added_files(directory, index)
    if not reasons and repo is not None:
        record = SourceRecord.model_validate(load_json(kept[SOURCE_FILE].decode("utf-8")))
        reasons += repository_problems(repo, record.repository) or [
            found for found in [_head_problem(record, repo)] if found
        ]
    if reasons:
        return _not_current(directory, reasons)
    manifest, problems = input_problems(index, lambda name: _bytes(kept, name))
    found, _ = parse_decisions(kept.get(DECISIONS_FILE, b"").decode("utf-8", "replace"))
    open_decisions = _open(found)
    blocking = {
        f"decision {item.id} is still open: {item.summary}"
        for item in found
        if item.status is DecisionStatus.OPEN
    }
    problems = [item for item in problems if item not in blocking]
    if manifest is None or problems:
        return _not_current(directory, problems)
    warnings, reasons = _preflight(directory, index)
    if reasons:
        return _not_current(directory, reasons)
    branch = manifest.source.target_branch
    missing: list[str] = []
    if repo is None:
        unchecked = [
            f"target branch {shown(branch)} was not checked on origin: no --repo was given"
        ]
    else:
        missing, unchecked = branch_findings(repo, branch)
    warnings = [*warnings, *unchecked]
    return _screen(
        directory,
        repo,
        destination,
        index,
        kept,
        manifest,
        open_decisions,
        warnings,
        missing,
        from_run,
        may_publish,
    )


def _bytes(kept: dict[str, bytes], name: str) -> bytes:
    if name not in kept:
        raise ValueError(f"{name} is too large to read")
    return kept[name]


def _cannot_authenticate(destination: dict[str, Any] | None) -> bool:
    return bool(
        destination and destination["kind"] == "api" and not destination["sign_in"]["ready"]
    )


def _blind_feedback(
    acceptance: AcceptanceManifest, index: BundleIndex, directory: Path
) -> list[str]:
    from relay_controller.blind_feedback import blind_checks, blind_warning
    from relay_controller.held_out import collect

    held = collect(acceptance, index, lambda path: directory / path)
    return [blind_warning(check_id) for check_id in blind_checks(acceptance.checks, held)]


def _screen(
    directory: Path,
    repo: Path | None,
    destination: dict[str, Any] | None,
    index: BundleIndex,
    kept: dict[str, bytes],
    manifest: RunManifest,
    open_decisions: list[dict[str, str]],
    prepared_warnings: list[str],
    missing_branch: list[str],
    from_run: str | None = None,
    may_publish: Callable[[str], Answer] | None = None,
) -> dict[str, Any]:
    source = SourceRecord.model_validate(load_json(kept[SOURCE_FILE].decode("utf-8")))
    checks_file = manifest.acceptance.checks_manifest
    attached = _attached(kept)
    acceptance = AcceptanceManifest.model_validate(load_json(kept[checks_file].decode("utf-8")))
    checks_sha = next(entry.sha256 for entry in index.files if entry.path == checks_file)
    listed = any(entry.path == SCOPING_FILE for entry in index.files)
    record, proof = read_scoping(kept, manifest, checks_sha, listed)
    unproven = unproven_tasks(record)
    proof["proven"] = record.proven if record else None
    proof["unproven_tasks"] = [{"id": key, "reason": shown(why)} for key, why in unproven.items()]
    scoped = {task.id: task for task in record.tasks} if record else {}
    kinds = {check.id: check for check in protect(acceptance, attached).checks}
    attempts = manifest.execution.max_semantic_attempts_per_task
    vetted = any(entry.path == VETTING_FILE for entry in index.files)
    trace, trace_state = read_vetting(kept, manifest, checks_sha, vetted)
    tried = {item.task: item for item in trace.wrong} if trace else {}
    changed = {item.task: item for item in trace.mutated} if trace else {}
    left = {item.task: item for item in trace.omitted} if trace else {}
    tasks = [
        _task(
            task,
            attempts,
            scoped.get(task.id),
            kinds,
            unproven.get(task.id),
            manifest.execution.escalation,
            tried.get(task.id),
            str(directory.resolve().parent),
            changed.get(task.id),
            left.get(task.id),
            _snapshot_lines(task, kinds, kept, repo) if task.change else None,
        )
        for task in manifest.tasks
    ]
    own = [
        *acceptance_warnings(manifest, acceptance),
        *manifest_warnings(manifest),
        *_blind_feedback(acceptance, index, directory),
    ]
    warnings = [*own, *(item for item in prepared_warnings if item not in own)]
    estimated = any(entry.path == ESTIMATE_FILE for entry in index.files)
    likely, state = read_estimate(kept, manifest, checks_sha, estimated)
    taken, found = read_carry(
        kept, manifest, checks_sha, any(entry.path == CARRY_FILE for entry in index.files)
    )
    refused = [*found["reasons"], *carry_gate(taken, from_run)]
    if refused:
        return _not_current(directory, refused)
    carried = tuple(item.id for item in taken.every_carried()) if taken else ()
    shares = taken.shares() if taken else {}
    money = _money(manifest, _estimate(likely, state), carried, shares)
    sent = _sent_to_service(manifest, destination, likely)
    mode = manifest.policy.publication
    later = False
    if may_publish is not None:
        repository = manifest.source.repository
        answer = may_publish(repository)
        later = answer.allowed is False
        if answer.configured and answer.allowed is None:
            warnings = [*warnings, sentences.publishing_unchecked(repository)]
        elif later:
            warnings = [*warnings, sentences.not_publishable(repository, answer.listed_as)]
    sandbox = manifest.policy.sandbox_deployment_profile
    settle = [
        *(["open_decision"] if open_decisions else []),
        *(["approve_ceiling"] if money["over_approval_line"] else []),
        *(["push_branch"] if missing_branch else []),
        *(["allow_unproven"] if proof["proven"] is False else []),
        *(["authenticate"] if _cannot_authenticate(destination) else []),
        *(["publish_later"] if later else []),
    ]
    status = "ready"
    for need, name in (
        ("authenticate", "cannot_authenticate"),
        ("push_branch", "no_target_branch"),
        ("publish_later", "cannot_publish_yet"),
        ("allow_unproven", "unproven"),
        ("approve_ceiling", "needs_approval"),
        ("open_decision", "blocked"),
    ):
        if need in settle:
            status = name
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "settle": settle,
        "exit_code": 0 if status == "ready" else 1,
        "pull_request": {
            "title": rendered_title(manifest.pull_title),
            "description": rendered_description(manifest.pull_description),
            "source": manifest.work_source,
            "closes": list(manifest.closes),
        },
        "where": _where(manifest, source, index, kept, repo, destination),
        "proof": proof,
        "authoring": _authoring(kept, directory),
        "vetting": _vetting(trace, trace_state),
        "tasks": tasks,
        "carry": _carry(taken, found),
        "notes": _notes(attached),
        "money": money,
        "publication": {
            "mode": mode.value,
            "opens_pull_request_at_once": publishes_automatically(mode),
            "deadline_hours": manifest.execution.deadline_hours,
            "max_attempt_hours": manifest.execution.max_attempt_hours,
            "answer_default_hours": manifest.execution.answer_default_hours,
            "breaker_budget_usd": (
                None
                if manifest.budget.breaker_model_usd is None
                else str(manifest.budget.breaker_model_usd)
            ),
            "sandbox_deployment": sandbox,
            "milestones": [
                {
                    "id": item.id,
                    "title": shown(item.title),
                    "tasks": list(item.tasks),
                    "depends_on": list(item.depends_on),
                }
                for item in manifest.milestones
            ],
        },
        "open": {
            "decisions": open_decisions,
            "problems": [shown(item) for item in missing_branch],
            "warnings": [shown(item) for item in warnings],
        },
        "advice": None if sent is False else ADVICE,
        "agreeing": {
            "sent_to_service": sent,
            "tasks": len(tasks),
            "tiers": sorted({t["tier"]["name"] if t["tier"] else t["route_policy"] for t in tasks}),
            "tiers_chosen_by": _choices(tasks),
            "gross_ceiling_usd": money["gross_ceiling_usd"],
            "publication": mode.value,
            "sandbox_deployment": sandbox,
            "milestones": len(manifest.milestones),
            "weak_or_unproven_tasks": sum(1 for t in tasks if t["strength"] in (*UNPROVEN, None)),
            "settle": settle,
            "submit_flags": [
                *shlex.split(flags(gross_ceiling(manifest, carried, shares), record)),
                *([LATER_FLAG] if later else []),
                *(["--from-run", taken.from_run] if taken else []),
                *(destination or {}).get("flags", []),
            ],
        },
        "prove_steps": [step.format(dir=directory) for step in PROVE_STEPS],
    }


def build(
    directory: Path,
    repo: Path | None = None,
    destination: dict[str, Any] | None = None,
    from_run: str | None = None,
    may_publish: Callable[[str], Answer] | None = None,
) -> dict[str, Any]:
    """The whole screen as JSON-ready data; `exit_code` says how the command ends."""
    try:
        data = _build(directory, repo, destination, from_run, may_publish)
    except Exception as error:
        data = _not_current(directory, [f"review could not read this directory: {explain(error)}"])
    return {"directory": str(directory), "repo": str(repo) if repo else None} | data

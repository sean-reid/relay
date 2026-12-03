"""What an owner agrees to by submitting a prepared handoff, as one data structure."""

import hashlib
import json
from pathlib import Path
from typing import Any

from relay_cli.prepare import RUN_APPROVAL_USD, Prepared, added_files, load_manifest, scoping_check
from relay_cli.text import shown
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.bundle import (
    DECISIONS_FILE,
    INDEX_FILE,
    RUN_FILE,
    SOURCE_FILE,
    BundleIndex,
    DecisionStatus,
    SourceRecord,
    content_hash,
    parse_decisions,
)
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest, Task, publishes_automatically
from relay_domain.proof import SCOPING_FILE, TIERS, ScopedTask, ScopingRecord, Strength
from relay_domain.routes import CODE_TIERS
from relay_store.gitio import GitError, text

SCHEMA_VERSION = "1.0"
PREFLIGHT_FILE = "preflight.json"
UNPROVEN = (Strength.WEAK.value, Strength.UNPROVEN.value)
ADVICE = (
    "if this repository is on the advice list, routing advice is recorded at submit "
    "and does not change the tier"
)
PROVE_STEPS = (
    "relay-controller prove {dir} --json > proof.json",
    "agentctl scope {dir} --proof proof.json",
)


def _hashed(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _stale(directory: Path, index: BundleIndex, repo: Path | None) -> list[str]:
    """Why the directory is no longer what `prepare` indexed; the same test `prove` applies."""
    reasons = []
    if content_hash(index.files) != index.content_sha256:
        reasons.append(f"{INDEX_FILE} does not match its own file list")
    for entry in index.files:
        path = directory / entry.path
        try:
            if path.is_symlink() or not path.is_file():
                reasons.append(f"{entry.path} is missing or not a plain file")
            elif _hashed(path) != entry.sha256:
                reasons.append(f"{entry.path} changed since prepare")
        except OSError as error:
            reasons.append(f"{entry.path}: {error.strerror or error}")
    reasons += added_files(directory, index)
    if repo is not None:
        try:
            record = SourceRecord.model_validate(
                load_json((directory / SOURCE_FILE).read_text("utf-8"))
            )
            head = text(repo, "rev-parse", "HEAD")
        except (OSError, ValueError, GitError) as error:
            reasons.append(f"could not compare with the repository: {explain(error)}")
        else:
            if head != record.base_commit:
                reasons.append(
                    f"the repository is at {head}, the bundle was prepared at {record.base_commit}"
                )
    return reasons


def _report(directory: Path) -> dict[str, Any] | None:
    try:
        found = json.loads((directory / PREFLIGHT_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _not_current(reasons: list[str], report: dict[str, Any] | None) -> dict[str, Any]:
    reported = [] if report is None else report.get("problems", [])
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "not_current",
        "exit_code": 2,
        "reasons": [shown(item) for item in reasons],
        "prepare_problems": [shown(str(item)) for item in reported],
    }


def _scoping(directory: Path, manifest: RunManifest) -> tuple[ScopingRecord | None, dict[str, Any]]:
    if not (directory / SCOPING_FILE).is_file():
        return None, {"state": "absent", "reasons": []}
    faults = scoping_check(directory, manifest)
    if not faults:
        try:
            text_ = (directory / SCOPING_FILE).read_text("utf-8")
            return ScopingRecord.model_validate(load_json(text_)), {
                "state": "current",
                "reasons": [],
            }
        except (OSError, ValueError) as error:
            faults = [f"{SCOPING_FILE}: {explain(error)}"]
    return None, {"state": "other_handoff", "reasons": [shown(item) for item in faults]}


def _tier(task: Task) -> dict[str, Any] | None:
    for tier in CODE_TIERS:
        if tier.policy == task.route_policy:
            return {"name": TIERS[tier.policy], "max_turns": tier.max_turns}
    return None


def _task(
    task: Task, attempts: int, found: ScopedTask | None, kinds: dict[str, str]
) -> dict[str, Any]:
    proved = {check.id: check for check in found.checks} if found else {}
    checks = []
    for check_id in task.acceptance_checks:
        item = proved.get(check_id)
        checks.append(
            {
                "id": check_id,
                "kind": kinds.get(check_id, "unknown"),
                "classification": item.classification if item else None,
                "strength": item.strength.value if item else None,
                "caution": item.caution if item else None,
            }
        )
    return {
        "id": task.id,
        "kind": task.kind.value,
        "goal": shown(task.goal),
        "depends_on": list(task.depends_on),
        "writable_paths": list(task.writable_paths),
        "environment": task.environment,
        "route_policy": task.route_policy,
        "tier": _tier(task),
        "chosen_by": found.chosen_by if found else None,
        "model_budget_usd": str(task.model_budget_usd),
        "attempts_allowed": attempts,
        "strength": found.strength.value if found else None,
        "strength_reason": found.strength_reason if found else None,
        "checks": checks,
    }


def _money(manifest: RunManifest) -> dict[str, Any]:
    budget = manifest.budget
    return {
        "model_usd": str(budget.model_usd),
        "verification_reserve_usd": str(budget.verification_model_reserve_usd),
        "compute_usd": str(budget.compute_usd),
        "other_usd": str(budget.other_usd),
        "gross_ceiling_usd": str(budget.total_usd),
        "approval_line_usd": str(RUN_APPROVAL_USD),
        "over_approval_line": budget.total_usd > RUN_APPROVAL_USD,
    }


def _read(
    directory: Path, manifest: RunManifest
) -> tuple[SourceRecord, AcceptanceManifest, list[Any]]:
    source = SourceRecord.model_validate(load_json((directory / SOURCE_FILE).read_text("utf-8")))
    checks = directory / manifest.acceptance.checks_manifest
    acceptance = AcceptanceManifest.model_validate(load_json(checks.read_text("utf-8")))
    decisions, _ = parse_decisions((directory / DECISIONS_FILE).read_text("utf-8"))
    return source, acceptance, list(decisions)


def build(directory: Path, repo: Path | None = None) -> dict[str, Any]:
    """The whole screen as JSON-ready data; `exit_code` says how the command ends."""
    return {"directory": str(directory)} | _build(directory, repo)


def _build(directory: Path, repo: Path | None) -> dict[str, Any]:
    report = _report(directory)
    try:
        index = BundleIndex.model_validate(load_json((directory / INDEX_FILE).read_text("utf-8")))
    except FileNotFoundError:
        return _not_current([f"{directory} is not prepared: {INDEX_FILE} is missing"], report)
    except (OSError, ValueError) as error:
        return _not_current([f"{INDEX_FILE}: {explain(error)}"], report)
    reasons = _stale(directory, index, repo)
    if report is None:
        reasons.append(f"{PREFLIGHT_FILE} is missing or unreadable")
    manifest = load_manifest(directory / RUN_FILE, Prepared(directory))
    if manifest is None:
        reasons.append(f"{RUN_FILE} cannot be read")
    if reasons or manifest is None or report is None:
        return _not_current(reasons, report)
    try:
        source, acceptance, decisions = _read(directory, manifest)
    except (OSError, ValueError) as error:
        return _not_current([explain(error)], report)
    record, proof = _scoping(directory, manifest)
    scoped = {task.id: task for task in record.tasks} if record else {}
    kinds = {check.id: check.adapter.value for check in acceptance.checks}
    attempts = manifest.execution.max_semantic_attempts_per_task
    tasks = [_task(task, attempts, scoped.get(task.id), kinds) for task in manifest.tasks]
    brief = next(entry for entry in index.files if entry.path == manifest.brief)
    open_decisions = [
        {"id": item.id, "summary": shown(item.summary)}
        for item in decisions
        if item.status is DecisionStatus.OPEN
    ]
    problems = [shown(str(item)) for item in report.get("problems", [])]
    blocked = bool(problems or open_decisions)
    money = _money(manifest)
    mode = manifest.policy.publication
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "blocked" if blocked else "ready",
        "exit_code": 1 if blocked else 0,
        "where": {
            "project": manifest.project_id,
            "repository": manifest.source.repository,
            "target_branch": manifest.source.target_branch,
            "commit": source.commit,
            "checkpoint": source.checkpoint,
            "base_commit": source.base_commit,
            "content_sha256": index.content_sha256,
            "brief": {"path": brief.path, "bytes": brief.size},
        },
        "proof": proof,
        "tasks": tasks,
        "money": money,
        "publication": {
            "mode": mode.value,
            "opens_pull_request_at_once": publishes_automatically(mode),
            "deadline_hours": manifest.execution.deadline_hours,
            "max_attempt_hours": manifest.execution.max_attempt_hours,
        },
        "open": {
            "decisions": open_decisions,
            "problems": problems,
            "warnings": [shown(str(item)) for item in report.get("warnings", [])],
        },
        "advice": ADVICE,
        "agreeing": {
            "tasks": len(tasks),
            "tiers": sorted({t["tier"]["name"] if t["tier"] else t["route_policy"] for t in tasks}),
            "gross_ceiling_usd": money["gross_ceiling_usd"],
            "publication": mode.value,
            "weak_or_unproven_tasks": sum(1 for t in tasks if t["strength"] in (*UNPROVEN, None)),
        },
        "prove_steps": [step.format(dir=directory) for step in PROVE_STEPS],
    }

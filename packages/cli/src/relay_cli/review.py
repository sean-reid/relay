"""What an owner agrees to by submitting a prepared handoff, as one data structure."""

import json
from pathlib import Path
from typing import Any

from relay_cli.bundle_read import plain, read_text, verify
from relay_cli.prepare import (
    RUN_APPROVAL_USD,
    acceptance_warnings,
    added_files,
    escalation_money,
    manifest_warnings,
)
from relay_cli.text import shown
from relay_domain.acceptance import AcceptanceManifest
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
from relay_domain.loading import explain, load_json
from relay_domain.manifest import Escalation, RunManifest, Task, publishes_automatically
from relay_domain.proof import (
    SCOPING_FILE,
    TIERS,
    ScopedTask,
    ScopingRecord,
    Strength,
    scoping_problems,
)
from relay_domain.routes import CODE_TIERS
from relay_store.gitio import GitError, text
from relay_store.verify import input_problems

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
        return [], [f"{PREFLIGHT_FILE} does not describe this bundle; run agentctl prepare"]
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


def _scoping(
    kept: dict[str, bytes], manifest: RunManifest, acceptance_sha256: str
) -> tuple[ScopingRecord | None, dict[str, Any]]:
    data = kept.get(SCOPING_FILE)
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


def _tier(task: Task) -> dict[str, Any] | None:
    for tier in CODE_TIERS:
        if tier.policy == task.route_policy:
            return {"name": TIERS[tier.policy], "max_turns": tier.max_turns}
    return None


def _task(
    task: Task,
    attempts: int,
    found: ScopedTask | None,
    kinds: dict[str, str],
    escalation: Escalation | None = None,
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
                "caution": shown(item.caution) if item and item.caution else None,
            }
        )
    data: dict[str, Any] = {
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
    if escalation is not None and escalation.to != task.route_policy:
        data["escalation"] = {"to": escalation.to, "max_attempts": escalation.max_attempts}
    return data


def _money(manifest: RunManifest) -> dict[str, Any]:
    budget = manifest.budget
    ceiling = budget.gross_ceiling_usd
    money: dict[str, Any] = {
        "model_usd": str(budget.model_usd),
        "verification_reserve_usd": str(budget.verification_model_reserve_usd),
        "compute_usd": str(budget.compute_usd),
        "other_usd": str(budget.other_usd),
        "gross_ceiling_usd": str(ceiling),
        "approval_line_usd": str(RUN_APPROVAL_USD),
        "over_approval_line": ceiling > RUN_APPROVAL_USD,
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


def _where(
    manifest: RunManifest, source: SourceRecord, index: BundleIndex, repo: Path | None
) -> dict[str, Any]:
    brief = next(entry for entry in index.files if entry.path == manifest.brief)
    return {
        "project": manifest.project_id,
        "repository": manifest.source.repository,
        "target_branch": manifest.source.target_branch,
        "commit": source.commit,
        "checkpoint": source.checkpoint,
        "base_commit": source.base_commit,
        "content_sha256": index.content_sha256,
        "brief": {"path": brief.path, "bytes": brief.size},
        "head_compared": repo is not None,
    }


def _build(directory: Path, repo: Path | None) -> dict[str, Any]:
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
        reasons += [found for found in [_head_problem(record, repo)] if found]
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
    return _screen(directory, repo, index, kept, manifest, open_decisions, warnings)


def _bytes(kept: dict[str, bytes], name: str) -> bytes:
    if name not in kept:
        raise ValueError(f"{name} is too large to read")
    return kept[name]


def _screen(
    directory: Path,
    repo: Path | None,
    index: BundleIndex,
    kept: dict[str, bytes],
    manifest: RunManifest,
    open_decisions: list[dict[str, str]],
    prepared_warnings: list[str],
) -> dict[str, Any]:
    source = SourceRecord.model_validate(load_json(kept[SOURCE_FILE].decode("utf-8")))
    checks_file = manifest.acceptance.checks_manifest
    acceptance = AcceptanceManifest.model_validate(load_json(kept[checks_file].decode("utf-8")))
    checks_sha = next(entry.sha256 for entry in index.files if entry.path == checks_file)
    record, proof = _scoping(kept, manifest, checks_sha)
    scoped = {task.id: task for task in record.tasks} if record else {}
    kinds = {check.id: check.adapter.value for check in acceptance.checks}
    attempts = manifest.execution.max_semantic_attempts_per_task
    tasks = [
        _task(task, attempts, scoped.get(task.id), kinds, manifest.execution.escalation)
        for task in manifest.tasks
    ]
    own = [*acceptance_warnings(manifest, acceptance), *manifest_warnings(manifest)]
    warnings = [*own, *(item for item in prepared_warnings if item not in own)]
    money = _money(manifest)
    mode = manifest.policy.publication
    sandbox = manifest.policy.sandbox_deployment_profile
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "blocked" if open_decisions else "ready",
        "exit_code": 1 if open_decisions else 0,
        "where": _where(manifest, source, index, repo),
        "proof": proof,
        "tasks": tasks,
        "money": money,
        "publication": {
            "mode": mode.value,
            "opens_pull_request_at_once": publishes_automatically(mode),
            "deadline_hours": manifest.execution.deadline_hours,
            "max_attempt_hours": manifest.execution.max_attempt_hours,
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
            "warnings": [shown(item) for item in warnings],
        },
        "advice": ADVICE,
        "agreeing": {
            "tasks": len(tasks),
            "tiers": sorted({t["tier"]["name"] if t["tier"] else t["route_policy"] for t in tasks}),
            "tiers_chosen_by": _choices(tasks),
            "gross_ceiling_usd": money["gross_ceiling_usd"],
            "publication": mode.value,
            "sandbox_deployment": sandbox,
            "milestones": len(manifest.milestones),
            "weak_or_unproven_tasks": sum(1 for t in tasks if t["strength"] in (*UNPROVEN, None)),
        },
        "prove_steps": [step.format(dir=directory) for step in PROVE_STEPS],
    }


def build(directory: Path, repo: Path | None = None) -> dict[str, Any]:
    """The whole screen as JSON-ready data; `exit_code` says how the command ends."""
    try:
        data = _build(directory, repo)
    except Exception as error:
        data = _not_current(directory, [f"review could not read this directory: {explain(error)}"])
    return {"directory": str(directory)} | data

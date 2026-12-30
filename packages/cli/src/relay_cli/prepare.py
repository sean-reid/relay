"""Turn a handoff directory into a validated, hashed bundle. Nothing is sent anywhere."""

import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from relay_cli.approval import RUN_APPROVAL_USD, over_line
from relay_cli.carry import CarryFrom, kept_carry, write_carry
from relay_cli.gates import gross_ceiling
from relay_cli.handoff_notes import NotesFrom, write_notes
from relay_cli.held_out import held_out_problems
from relay_cli.replay_warnings import replay_warnings
from relay_cli.repository import repository_problems
from relay_cli.source import Capture, capture, write_bundle
from relay_cli.unenforced import unenforced_warnings
from relay_domain.acceptance import (
    RUNS_ARGV,
    AcceptanceManifest,
    bundle_problems,
    bundle_warnings,
)
from relay_domain.authoring import AUTHORING_STATE_FILE
from relay_domain.bundle import (
    ATTACHMENTS_DIR,
    DECISIONS_FILE,
    INDEX_FILE,
    RUN_FILE,
    SOURCE_BUNDLE_FILE,
    SOURCE_FILE,
    BundleFile,
    BundleIndex,
    ContextManifest,
    Decision,
    DecisionStatus,
    SourceRecord,
    content_hash,
    parse_decisions,
)
from relay_domain.carry import UNTRIED
from relay_domain.commandline import relay_command
from relay_domain.environments import GENERIC
from relay_domain.funding import funding_problems
from relay_domain.handoff_notes import overlap_problems, protect
from relay_domain.hashing import manifest_hash
from relay_domain.held_out import held_out_prefixes, held_out_warnings, within
from relay_domain.loading import explain, load_json, load_yaml
from relay_domain.manifest import Publication, RunManifest
from relay_domain.proof import SCOPING_FILE, scoping_problems
from relay_domain.routes import escalation_refusal
from relay_publish.pulltext import text_problems
from relay_store.gitio import GitError, git

REPORT_FILES = ("preflight.md", "preflight.json", AUTHORING_STATE_FILE)
OS_NOISE = frozenset({".DS_Store", "Thumbs.db"})
PUBLICATION_LINES = {
    Publication.AUTO_MERGE_AFTER_CHECKS.value: (
        "relay opens the pull request after checks and does not merge it"
    ),
    Publication.PULL_REQUEST_ONLY.value: "opens a pull request only",
    Publication.ON_REQUEST.value: "waits until you ask for the pull request",
}
RESERVE_FLOOR = Decimal("0.15")
_COMMIT_LINE = re.compile(r"(?m)^(\s+commit:\s*)[\"']?[0-9a-f]{40,64}[\"']?[ \t]*$")


@dataclass
class Prepared:
    directory: Path
    manifest: RunManifest | None = None
    source: Capture | None = None
    index: BundleIndex | None = None
    decisions: tuple[Decision, ...] = ()
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    carried: tuple[str, ...] = ()
    shares: dict[str, Decimal] = field(default_factory=dict)
    reported: bool = False

    @property
    def ready(self) -> bool:
        return not self.problems and self.index is not None


def prepare(
    directory: Path,
    repo: Path,
    include: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
    owner_emails: tuple[str, ...] = (),
    carry_from: CarryFrom | None = None,
    notes_from: NotesFrom | None = None,
    without_notes: bool = False,
) -> Prepared:
    """Capture the source, validate every bundle file, and write the index and the report."""
    result = Prepared(directory=directory)
    run_path = directory / RUN_FILE
    manifest = load_manifest(run_path, result)
    if manifest is not None:
        result.problems += repository_problems(repo, manifest.source.repository)
        if result.problems:
            result.manifest = manifest
            return result
    for stale in (INDEX_FILE, SOURCE_FILE, SOURCE_BUNDLE_FILE):
        (directory / stale).unlink(missing_ok=True)
    if manifest is None:
        return _finish(result)

    if manifest.source.source_bundle not in (None, SOURCE_BUNDLE_FILE):
        result.problems.append(
            f"{RUN_FILE}: source.source_bundle is {SOURCE_BUNDLE_FILE}, the file prepare writes"
        )
        return _finish(result)

    captured = capture(repo, include, exclude, ignore=directory, owner_emails=owner_emails)
    result.source = captured
    result.problems += captured.problems
    if captured.problems:
        result.manifest = manifest
        return _finish(result)

    if manifest.source.commit != captured.commit:
        manifest = _pin_commit(run_path, captured.commit, result)
        if manifest is None:
            return _finish(result)
    result.manifest = manifest

    acceptance = check_bundle(result, directory, manifest, repo, captured.commit)
    if result.problems:
        return _finish(result)

    try:
        digest = write_bundle(repo, captured.commit, directory / SOURCE_BUNDLE_FILE)
    except (GitError, OSError) as error:
        result.problems.append(f"could not write {SOURCE_BUNDLE_FILE}: {error}")
        return _finish(result)
    record = SourceRecord(
        schema_version="1.0",
        repository=manifest.source.repository,
        commit=captured.commit,
        base_commit=captured.base_commit,
        checkpoint=captured.checkpoint,
        captured_paths=captured.captured,
        excluded_paths=captured.excluded,
        submodules=captured.submodules,
        lfs_paths=captured.lfs_paths,
        source_bundle=SOURCE_BUNDLE_FILE,
        source_bundle_sha256=digest,
    )
    (directory / SOURCE_FILE).write_text(_dump(record.model_dump(mode="json")))

    attached, faults = write_notes(directory, notes_from, manifest.source.repository, without_notes)
    result.problems += faults
    if attached is not None and attached.skipped:
        result.warnings.append(
            f"prepared without the notes of {manifest.source.repository}, as asked"
        )
    if acceptance is not None:
        result.problems += overlap_problems(manifest, acceptance, attached)
    held = held_out_prefixes(acceptance) if acceptance is not None else ()
    if acceptance is not None:
        loose = list_files(directory, Prepared(directory, manifest=manifest), held)
        if carry_from is not None:
            found, faults = write_carry(
                directory,
                carry_from,
                manifest,
                protect(acceptance, attached),
                captured.commit,
                loose,
                attached,
            )
        else:
            found, faults = kept_carry(directory, manifest, loose, attached)
        result.problems += faults
        if found and found.merge_untried and found.every_carried():
            result.warnings.append(UNTRIED)
        result.carried = tuple(item.id for item in found.every_carried()) if found else ()
        result.shares = found.shares() if found else {}
    files = list_files(directory, result, held)
    if acceptance is not None:
        result.problems += held_out_problems(directory, repo, captured, manifest, acceptance, files)
    if result.problems:
        return _finish(result)
    result.index = BundleIndex(
        schema_version="1.0",
        manifest_sha256=manifest_hash(manifest),
        content_sha256=content_hash(files),
        files=files,
    )
    (directory / INDEX_FILE).write_text(_dump(result.index.model_dump(mode="json")))
    return _finish(result)


def check_bundle(
    result: Prepared, directory: Path, manifest: RunManifest, repo: Path, commit: str
) -> AcceptanceManifest | None:
    """Read every file the manifest names and record what is wrong with them and with the pair."""
    acceptance = _load(directory / manifest.acceptance.checks_manifest, AcceptanceManifest, result)
    if acceptance is not None:
        result.problems += bundle_problems(manifest, acceptance)
        result.warnings += acceptance_warnings(manifest, acceptance)
        result.warnings += replay_warnings(directory, acceptance)
    result.problems += scoping_check(directory, manifest)
    context = _load(directory / manifest.context, ContextManifest, result)
    if context is not None:
        result.problems += _context_problems(context, manifest, repo, commit)
    if not (directory / manifest.brief).is_file():
        result.problems.append(f"{manifest.brief} is missing")
    result.decisions = _decisions(directory / DECISIONS_FILE, result)
    result.problems += [
        f"decision {decision.id} is still open: {decision.summary}"
        for decision in result.decisions
        if decision.status is DecisionStatus.OPEN
    ]
    result.problems += funding_problems(manifest)
    result.problems += text_problems(manifest)
    result.warnings += manifest_warnings(manifest)
    return acceptance


def acceptance_warnings(manifest: RunManifest, acceptance: AcceptanceManifest) -> list[str]:
    """What is worth saying about the checks, from the two files alone."""
    return [
        *bundle_warnings(manifest, acceptance),
        *held_out_warnings(acceptance),
        *_path_warnings(acceptance),
    ]


def manifest_warnings(manifest: RunManifest) -> list[str]:
    return [
        *_budget_warnings(manifest),
        *unenforced_warnings(manifest),
        *_escalation_warnings(manifest),
    ]


def _escalation_warnings(manifest: RunManifest) -> list[str]:
    block = manifest.execution.escalation
    if block is None:
        return []
    return [
        f"task {task.id} {why} and will not escalate"
        for task in manifest.tasks
        if (why := escalation_refusal(task.route_policy, block.to))
    ]


def scoping_check(directory: Path, manifest: RunManifest) -> list[str]:
    """A scoping record, when one is attached, must describe this manifest and acceptance file."""
    record = directory / SCOPING_FILE
    if not record.is_file():
        return []
    try:
        raw = (directory / manifest.acceptance.checks_manifest).read_bytes()
        return scoping_problems(record.read_bytes(), manifest, hashlib.sha256(raw).hexdigest())
    except OSError as error:
        return [f"{SCOPING_FILE}: {error}"]


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def load_manifest(path: Path, result: Prepared) -> RunManifest | None:
    try:
        return RunManifest.model_validate(load_yaml(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as error:
        result.problems.append(f"{path.name}: {explain(error)}")
        return None


def _load[T: (AcceptanceManifest, ContextManifest)](
    path: Path, model: type[T], result: Prepared
) -> T | None:
    try:
        return model.model_validate(load_json(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as error:
        result.problems.append(f"{path.name}: {explain(error)}")
        return None


def _pin_commit(path: Path, commit: str, result: Prepared) -> RunManifest | None:
    """Write the captured commit into run.yaml, touching that one value and nothing else."""
    original = path.read_text(encoding="utf-8")
    updated, count = _COMMIT_LINE.subn(rf'\g<1>"{commit}"', original)
    if count != 1:
        result.problems.append(
            f"{path.name}: source.commit must be {commit}; set it by hand, "
            "the file has no single commit line to update"
        )
        return None
    path.write_text(updated, encoding="utf-8")
    manifest = load_manifest(path, result)
    if manifest is not None and manifest.source.commit != commit:
        path.write_text(original, encoding="utf-8")
        result.problems.append(f"{path.name}: source.commit must be {commit}; set it by hand")
        return None
    result.warnings.append(f"{path.name}: source.commit set to {commit}")
    return manifest


def _context_problems(
    context: ContextManifest, manifest: RunManifest, repo: Path, commit: str
) -> list[str]:
    known = {task.id for task in manifest.tasks}
    problems = [
        f"context names unknown task {task_id}" for task_id in context.tasks if task_id not in known
    ]
    for task_id, entries in context.tasks.items():
        for entry in entries:
            blob = git(repo, "cat-file", "blob", f"{commit}:{entry.path}", check=False)
            if blob.returncode != 0:
                problems.append(f"context for {task_id}: {entry.path} is not in the source commit")
            elif hashlib.sha256(blob.stdout).hexdigest() != entry.sha256:
                problems.append(
                    f"context for {task_id}: {entry.path} changed since its hash was recorded"
                )
    return problems


def _decisions(path: Path, result: Prepared) -> tuple[Decision, ...]:
    if not path.is_file():
        result.problems.append(f"{path.name} is missing")
        return ()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as error:
        result.problems.append(f"{path.name}: {error}")
        return ()
    found, problems = parse_decisions(text)
    result.problems += problems
    return found


def _path_warnings(acceptance: AcceptanceManifest) -> list[str]:
    warnings = [
        f"check {check.id} runs {check.argv[0]}, which is not on this PATH; "
        f"{relay_command('prove')} --runner local will not be able to start it"
        for check in acceptance.checks
        if check.adapter in RUNS_ARGV
        and check.environment != GENERIC
        and check.argv
        and "/" not in check.argv[0]
        and shutil.which(check.argv[0]) is None
    ]
    if any(check.environment == GENERIC for check in acceptance.checks):
        warnings.append(
            f"{relay_command('prove')} --runner local runs checks on this machine, so proving the "
            "generic@1 checks that way needs relay-doc, with relay_doc_text.py beside it, and pandoc on this PATH"
        )
    return warnings


def _budget_warnings(manifest: RunManifest) -> list[str]:
    budget = manifest.budget
    warnings = []
    if (
        budget.model_usd
        and budget.verification_model_reserve_usd < budget.model_usd * RESERVE_FLOOR
    ):
        warnings.append(
            f"the verification reserve is {budget.verification_model_reserve_usd} of a "
            f"{budget.model_usd} model budget, under the usual 15 percent"
        )
    return warnings


def list_files(directory: Path, result: Prepared, held: tuple[str, ...]) -> tuple[BundleFile, ...]:
    assert result.manifest is not None
    manifest = result.manifest
    expected = {
        RUN_FILE,
        manifest.brief,
        manifest.context,
        manifest.acceptance.checks_manifest,
        DECISIONS_FILE,
        SOURCE_FILE,
        SOURCE_BUNDLE_FILE,
    }
    files: list[BundleFile] = []
    for path in sorted(
        directory.rglob("*"), key=lambda found: found.relative_to(directory).as_posix()
    ):
        relative = path.relative_to(directory).as_posix()
        if relative in (INDEX_FILE, *REPORT_FILES) or (path.is_dir() and not path.is_symlink()):
            continue
        if path.name in OS_NOISE:
            continue
        if path.is_symlink():
            result.problems.append(f"{relative} is a symlink; bundles hold plain files")
            continue
        if (
            relative not in expected
            and not relative.startswith(f"{ATTACHMENTS_DIR}/")
            and not any(within(relative, prefix) for prefix in held)
        ):
            result.problems.append(
                f"{relative} is not part of a bundle; move it under {ATTACHMENTS_DIR}/ or remove it"
            )
            continue
        if not path.is_file():
            result.problems.append(f"{relative} is not a regular file; bundles hold plain files")
            continue
        try:
            data = path.read_bytes()
        except OSError as error:
            result.problems.append(f"{relative}: {error}")
            continue
        files.append(
            BundleFile(path=relative, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        )
    return tuple(files)


def added_files(directory: Path, index: BundleIndex) -> list[str]:
    listed = {entry.path for entry in index.files}
    problems = []
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_dir() and not path.is_symlink():
            continue
        if relative in (INDEX_FILE, *REPORT_FILES) or path.name in OS_NOISE or relative in listed:
            continue
        problems.append(f"{relative} was added after the bundle was prepared")
    return problems


def _finish(result: Prepared) -> Prepared:
    report = summarize(result)
    (result.directory / "preflight.json").write_text(_dump(report))
    (result.directory / "preflight.md").write_text(render(report))
    result.reported = True
    return result


def summarize(result: Prepared) -> dict[str, Any]:
    """The preflight report as data: what would be submitted and what stands in the way."""
    report: dict[str, Any] = {
        "ready": result.ready,
        "problems": result.problems,
        "warnings": result.warnings,
    }
    if result.source is not None:
        report["source"] = {
            "commit": result.source.commit,
            "base_commit": result.source.base_commit,
            "checkpoint": result.source.checkpoint,
            "captured": list(result.source.captured),
            "excluded": list(result.source.excluded),
            "submodules": [module.path for module in result.source.submodules],
            "lfs_paths": list(result.source.lfs_paths),
        }
    manifest = result.manifest
    if manifest is not None:
        total = gross_ceiling(manifest, result.carried, result.shares)
        report["run"] = {
            "project": manifest.project_id,
            "repository": manifest.source.repository,
            "target_branch": manifest.source.target_branch,
            "tasks": [
                {
                    "id": task.id,
                    "kind": task.kind.value,
                    "environment": task.environment,
                    "route_policy": task.route_policy,
                    "model_budget_usd": str(task.model_budget_usd),
                    "checks": list(task.acceptance_checks),
                }
                for task in manifest.tasks
            ],
            "gross_ceiling_usd": str(total),
            "needs_run_approval": over_line(total),
            "publication": manifest.policy.publication.value,
            "sandbox_deployment": manifest.policy.sandbox_deployment_profile,
        }
        if pool := escalation_money(manifest):
            report["run"]["escalation"] = pool
        if manifest.milestones:
            report["run"]["milestones"] = [
                {"id": milestone.id, "tasks": len(milestone.tasks)}
                for milestone in manifest.milestones
            ]
        report["unresolved_decisions"] = [
            decision.id for decision in result.decisions if decision.status is DecisionStatus.OPEN
        ]
    if result.index is not None:
        report["bundle"] = {
            "manifest_sha256": result.index.manifest_sha256,
            "content_sha256": result.index.content_sha256,
            "files": [entry.path for entry in result.index.files],
            "attachments": [
                entry.path
                for entry in result.index.files
                if entry.path.startswith(f"{ATTACHMENTS_DIR}/")
            ],
        }
    return report


def escalation_money(manifest: RunManifest) -> dict[str, str] | None:
    """The pool a handoff adds to its ceiling, the tier it pays for, and the per-task figure."""
    block, pool = manifest.execution.escalation, manifest.budget.escalation_model_usd
    if block is None or pool is None:
        return None
    return {"pool_usd": str(pool), "to": block.to, "task_budget_usd": str(block.task_budget_usd)}


def _milestone_lines(run: dict[str, Any]) -> list[str]:
    if not run.get("milestones"):
        return []
    listed = ", ".join(
        f"{item['id']} ({item['tasks']} {'task' if item['tasks'] == 1 else 'tasks'})"
        for item in run["milestones"]
    )
    return [f"- Milestones: {listed}"]


def _pool_lines(run: dict[str, Any]) -> list[str]:
    pool = run.get("escalation")
    if not pool:
        return []
    return [
        f"- Escalation pool ${pool['pool_usd']} for {pool['to']}, ${pool['task_budget_usd']} per task"
    ]


def render(report: dict[str, Any]) -> str:
    lines = [
        "# Preflight",
        "",
        "Ready to submit." if report["ready"] else "Not ready to submit.",
        "",
    ]
    for title, key in (("Problems", "problems"), ("Warnings", "warnings")):
        if report[key]:
            lines += [f"## {title}", "", *(f"- {item}" for item in report[key]), ""]
    source = report.get("source")
    if source:
        kind = (
            "checkpoint of uncommitted work" if source["checkpoint"] else "the checked-out commit"
        )
        lines += ["## Source", "", f"- Commit `{source['commit']}` ({kind})"]
        if source["checkpoint"]:
            lines.append(f"- On top of `{source['base_commit']}`")
        lines += [f"- Captured: `{path}`" for path in source["captured"]]
        lines += [f"- Left out: `{path}`" for path in source["excluded"]]
        lines += [f"- Submodule: `{path}`" for path in source["submodules"]]
        lines += [f"- Git LFS: `{path}`" for path in source["lfs_paths"]]
        lines.append("")
    run = report.get("run")
    if run:
        merge = PUBLICATION_LINES[run["publication"]]
        approval = (
            f" (above ${RUN_APPROVAL_USD}, needs approval)" if run["needs_run_approval"] else ""
        )
        lines += [
            "## Run",
            "",
            f"- Project `{run['project']}` on `{run['repository']}`, target `{run['target_branch']}`",
            f"- Gross ceiling ${run['gross_ceiling_usd']}{approval}",
            *_pool_lines(run),
            f"- Publication: {merge}",
            f"- Sandbox deployment: {run['sandbox_deployment'] or 'not authorized'}",
            *_milestone_lines(run),
            "",
            "| Task | Kind | Environment | Route policy | Model budget | Checks |",
            "| --- | --- | --- | --- | --- | --- |",
            *(
                f"| {task['id']} | {task['kind']} | {task['environment']} | {task['route_policy']} "
                f"| ${task['model_budget_usd']} | {', '.join(task['checks'])} |"
                for task in run["tasks"]
            ),
            "",
        ]
    bundle = report.get("bundle")
    if bundle:
        lines += [
            "## Bundle",
            "",
            f"- Manifest sha256 `{bundle['manifest_sha256']}`",
            f"- Content sha256 `{bundle['content_sha256']}`",
            *(f"- `{path}`" for path in bundle["files"]),
            "",
        ]
    return "\n".join(lines)

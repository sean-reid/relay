"""What the store checks about a bundle's contents before it will queue a run from it."""

from collections.abc import Callable

import yaml

from relay_domain.acceptance import AcceptanceManifest, bundle_problems
from relay_domain.bundle import (
    ATTACHMENTS_DIR,
    DECISIONS_FILE,
    RUN_FILE,
    SOURCE_BUNDLE_FILE,
    SOURCE_FILE,
    BundleIndex,
    ContextManifest,
    DecisionStatus,
    SourceRecord,
    parse_decisions,
)
from relay_domain.handoff_notes import (
    NOTES_FILE,
    AttachedNotes,
    notes_problems,
    overlap_problems,
)
from relay_domain.hashing import manifest_hash
from relay_domain.held_out import held_out_prefixes, held_out_problems, within
from relay_domain.loading import explain, load_json, load_yaml
from relay_domain.manifest import RunManifest


def input_problems(
    index: BundleIndex, read: Callable[[str], bytes]
) -> tuple[RunManifest | None, list[str]]:
    """Check files that already match the index. Nothing here needs the source repository."""
    listed = {entry.path: entry for entry in index.files}
    problems: list[str] = []

    def load[T](name: str, parse: Callable[[str], T]) -> T | None:
        if name not in listed:
            problems.append(f"{name} is not in the bundle")
            return None
        try:
            return parse(read(name).decode("utf-8"))
        except (ValueError, yaml.YAMLError) as error:
            problems.append(f"{name}: {explain(error)}")
            return None

    manifest = load(RUN_FILE, lambda text: RunManifest.model_validate(load_yaml(text)))
    if manifest is None:
        return None, problems
    if manifest_hash(manifest) != index.manifest_sha256:
        problems.append(f"{RUN_FILE} does not have the manifest hash the index records")

    checks = manifest.acceptance.checks_manifest
    acceptance = load(checks, lambda text: AcceptanceManifest.model_validate(load_json(text)))
    held: tuple[str, ...] = ()
    if acceptance is not None:
        problems += bundle_problems(manifest, acceptance)
        problems += held_out_problems(manifest, acceptance, index.files)
        held = held_out_prefixes(acceptance)

    if NOTES_FILE in listed:
        found = notes_problems(read(NOTES_FILE), manifest.source.repository)
        problems += found
        if not found and acceptance is not None:
            attached = AttachedNotes.model_validate(load_json(read(NOTES_FILE).decode("utf-8")))
            problems += overlap_problems(manifest, acceptance, attached)

    context = load(manifest.context, lambda text: ContextManifest.model_validate(load_json(text)))
    if context is not None:
        known = {task.id for task in manifest.tasks}
        problems += [
            f"context names unknown task {task_id}"
            for task_id in context.tasks
            if task_id not in known
        ]

    if manifest.brief not in listed:
        problems.append(f"{manifest.brief} is not in the bundle")

    parsed = load(DECISIONS_FILE, parse_decisions)
    if parsed is not None:
        decisions, decision_problems = parsed
        problems += decision_problems
        problems += [
            f"decision {decision.id} is still open: {decision.summary}"
            for decision in decisions
            if decision.status is DecisionStatus.OPEN
        ]

    source = load(SOURCE_FILE, lambda text: SourceRecord.model_validate(load_json(text)))
    if source is not None:
        problems += _source_problems(source, manifest, index)

    expected = {
        RUN_FILE,
        manifest.brief,
        manifest.context,
        checks,
        DECISIONS_FILE,
        SOURCE_FILE,
        SOURCE_BUNDLE_FILE,
    }
    problems += [
        f"{path} is not part of a bundle"
        for path in listed
        if path not in expected
        and not path.startswith(f"{ATTACHMENTS_DIR}/")
        and not any(within(path, prefix) for prefix in held)
    ]
    return manifest, problems


def _source_problems(source: SourceRecord, manifest: RunManifest, index: BundleIndex) -> list[str]:
    problems = []
    if source.commit != manifest.source.commit:
        problems.append(
            f"{SOURCE_FILE} records commit {source.commit}, "
            f"{RUN_FILE} names {manifest.source.commit}"
        )
    if source.repository != manifest.source.repository:
        problems.append(
            f"{SOURCE_FILE} records repository {source.repository}, "
            f"{RUN_FILE} names {manifest.source.repository}"
        )
    bundle = next((entry for entry in index.files if entry.path == SOURCE_BUNDLE_FILE), None)
    if source.source_bundle != SOURCE_BUNDLE_FILE or bundle is None:
        problems.append(f"{SOURCE_BUNDLE_FILE} is not in the bundle")
    elif bundle.sha256 != source.source_bundle_sha256:
        problems.append(f"{SOURCE_BUNDLE_FILE} does not have the hash {SOURCE_FILE} records")
    return problems

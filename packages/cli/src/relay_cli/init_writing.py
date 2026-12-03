"""The relay-doc checks a document task derives, and the sources they trust."""

import json
from pathlib import Path
from typing import Any

from relay_cli.init_files import head_paths, tracked_file
from relay_cli.init_spec import HandoffSpec, TaskSpec
from relay_domain.acceptance import CheckAdapter
from relay_domain.environments import GENERIC
from relay_domain.identifiers import glob_covers

PROGRAM = "relay-doc"


def source_pins(task: TaskSpec, paths: frozenset[str]) -> tuple[list[str], list[str]]:
    """The protected patterns for the task's sources, and the sources the commit lacks."""
    pins: list[str] = []
    missing: list[str] = []
    for source in task.document.sources if task.document else ():
        if source in paths:
            pins.append(source)
        elif any(path.startswith(f"{source}/") for path in paths):
            pins.append(f"{source}/**")
        else:
            missing.append(source)
    return pins, missing


def _given_map_problems(repo: Path, task: TaskSpec) -> list[str]:
    document = task.document
    if document is None or document.claims is None or not document.claims_given:
        return []
    who = f"task {task.id}"
    blob = tracked_file(repo, document.claims)
    if blob is None:
        return [f"{who}: the claims map {document.claims} is not a regular file at HEAD"]
    try:
        listed = json.loads(blob).get("claims")
        found = [item["source"] for item in listed]
    except (ValueError, AttributeError, TypeError, KeyError):
        return [f"{who}: the claims map {document.claims} is not a list of claims with sources"]
    return [
        f"{who}: the claims map {document.claims} cites {source!r}, outside the task's sources"
        for source in dict.fromkeys(found)
        if not isinstance(source, str)
        or not any(glob_covers(pin, source) for pin in document.sources)
    ]


def document_pins(repo: Path, spec: HandoffSpec) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    """The protected paths of each document task's checks, and what stops the task being written."""
    paths = head_paths(repo)
    pins: dict[str, tuple[str, ...]] = {}
    problems: list[str] = []
    for task in spec.tasks:
        document = task.document
        if document is None:
            continue
        sources, missing = source_pins(task, paths)
        problems += [f"task {task.id}: the source {name} is not in the commit" for name in missing]
        problems += _given_map_problems(repo, task)
        protected = [
            *sources,
            *([document.claims] if document.claims_given and document.claims else []),
        ]
        pins[task.id] = tuple(protected)
    return pins, problems


def document_checks(task: TaskSpec, protected: tuple[str, ...]) -> list[dict[str, Any]]:
    """The relay-doc command checks of a document task, in the order the task lists them."""
    document = task.document
    if document is None:
        return []
    path = document.path
    argv: dict[str, list[str]] = {
        "sections": [
            "sections",
            path,
            *(f"--require={title}" for title in document.sections),
            *(["--order"] if document.ordered else []),
        ],
        "words": [
            "words",
            path,
            *([f"--min={document.min_words}"] if document.min_words is not None else []),
            *([f"--max={document.max_words}"] if document.max_words is not None else []),
        ],
        "links": ["links", path],
        "claims": [
            "claims",
            document.claims or "",
            f"--document={path}",
            f"--min-claims={document.min_claims}",
            *(f"--source={source}" for source in document.sources),
        ],
        "build": ["build", path, "--to=html"],
    }
    checks = []
    for name in document.check_names:
        item: dict[str, Any] = {
            "id": f"{task.id}-{name}",
            "adapter": CheckAdapter.COMMAND.value,
            "version": 1,
            "environment": GENERIC,
            "argv": [PROGRAM, *argv[name]],
            "timeout_seconds": task.check_timeout_seconds,
        }
        if protected:
            item["protected_paths"] = list(protected)
        checks.append(item)
    return checks

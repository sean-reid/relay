"""Publish the JSON Schemas and validate handoff files against the contracts."""

import argparse
import json
import sys
from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from relay_domain.acceptance import AcceptanceManifest, missing_checks
from relay_domain.events import Event
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest
from relay_domain.results import TaskResult

PUBLISHED: dict[str, type[BaseModel]] = {
    "run-manifest": RunManifest,
    "acceptance-manifest": AcceptanceManifest,
    "task-result": TaskResult,
    "event": Event,
}


def render(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), indent=2, sort_keys=True) + "\n"


def export(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, model in PUBLISHED.items():
        path = directory / f"{name}.schema.json"
        path.write_text(render(model))
        written.append(path)
    return written


def stale(directory: Path) -> list[Path]:
    """Schema files that are missing or differ from what the contracts produce now."""
    out = []
    for name, model in PUBLISHED.items():
        path = directory / f"{name}.schema.json"
        if not path.is_file() or path.read_text() != render(model):
            out.append(path)
    return out


def validate(run_path: Path) -> list[str]:
    """Validate `run.yaml` and the acceptance manifest it names. Returns problems, empty if none."""
    try:
        manifest = RunManifest.model_validate(yaml.safe_load(run_path.read_text()))
    except (ValidationError, yaml.YAMLError, OSError) as error:
        return [f"{run_path}: {error}"]
    checks_path = run_path.parent / manifest.acceptance.checks_manifest
    try:
        acceptance = AcceptanceManifest.model_validate_json(checks_path.read_text())
    except (ValidationError, OSError) as error:
        return [f"{checks_path}: {error}"]
    return [
        f"task {task_id} requires undefined checks: {', '.join(absent)}"
        for task_id, absent in missing_checks(manifest, acceptance).items()
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="relay-schema", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export_cmd = commands.add_parser("export", help="write the JSON Schemas into a directory")
    export_cmd.add_argument("directory", type=Path)
    export_cmd.add_argument(
        "--check", action="store_true", help="write nothing; fail if the files are out of date"
    )
    validate_cmd = commands.add_parser(
        "validate", help="validate run.yaml and its acceptance manifest"
    )
    validate_cmd.add_argument("run", type=Path)
    args = parser.parse_args(argv)

    if args.command == "export":
        if args.check:
            outdated = stale(args.directory)
            for path in outdated:
                print(f"out of date: {path}", file=sys.stderr)
            return 1 if outdated else 0
        for path in export(args.directory):
            print(path)
        return 0

    problems = validate(args.run)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    manifest = RunManifest.model_validate(yaml.safe_load(args.run.read_text()))
    print(f"valid  manifest sha256 {manifest_hash(manifest)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Publish the JSON Schemas and validate handoff files against the contracts."""

import argparse
import json
import sys
from pathlib import Path

import yaml
from pydantic import BaseModel

from relay_domain.acceptance import AcceptanceManifest, bundle_problems
from relay_domain.advice import AdviceRecord
from relay_domain.breaker import BreakerRecord
from relay_domain.bundle import BundleIndex, ContextManifest, Decision, SourceRecord
from relay_domain.control import RunControl, StoreControl
from relay_domain.events import Event
from relay_domain.hashing import manifest_hash
from relay_domain.leases import Lease
from relay_domain.lifecycle import LifecycleRecord
from relay_domain.loading import load_json, load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.outbox import Delivery
from relay_domain.progress import LiveStatus
from relay_domain.publishing import PublishRequest
from relay_domain.questions import Question
from relay_domain.results import SubmittedResult, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.stacking import MilestoneRecord, StackRecord
from relay_domain.summary import RunSummary
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord
from relay_domain.worker_status import WorkerStatus

PUBLISHED: dict[str, type[BaseModel]] = {
    "run-manifest": RunManifest,
    "acceptance-manifest": AcceptanceManifest,
    "task-result": TaskResult,
    "submitted-result": SubmittedResult,
    "lease": Lease,
    "source-record": SourceRecord,
    "context-manifest": ContextManifest,
    "decision": Decision,
    "bundle-index": BundleIndex,
    "event": Event,
    "run-record": RunRecord,
    "task-record": TaskRecord,
    "attempt-record": AttemptRecord,
    "candidate-record": CandidateRecord,
    "publish-request": PublishRequest,
    "question": Question,
    "run-summary": RunSummary,
    "milestone-record": MilestoneRecord,
    "stack-record": StackRecord,
    "run-control": RunControl,
    "store-control": StoreControl,
    "delivery": Delivery,
    "lifecycle-record": LifecycleRecord,
    "worker-status": WorkerStatus,
    "routing-advice": AdviceRecord,
    "breaker-record": BreakerRecord,
    "live-status": LiveStatus,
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


def validate(run_path: Path) -> tuple[RunManifest | None, list[str]]:
    """Validate `run.yaml` and the acceptance manifest it names."""
    try:
        manifest = RunManifest.model_validate(load_yaml(run_path.read_text(encoding="utf-8")))
    except (ValueError, yaml.YAMLError, OSError) as error:
        return None, [f"{run_path}: {error}"]
    checks_path = run_path.parent / manifest.acceptance.checks_manifest
    try:
        acceptance = AcceptanceManifest.model_validate(
            load_json(checks_path.read_text(encoding="utf-8"))
        )
    except (ValueError, OSError) as error:
        return None, [f"{checks_path}: {error}"]
    return manifest, bundle_problems(manifest, acceptance)


def main(argv: list[str] | None = None, prog: str = "relay-schema") -> int:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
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

    manifest, problems = validate(args.run)
    for problem in problems:
        print(problem, file=sys.stderr)
    if manifest is None or problems:
        return 1
    print(f"valid  manifest sha256 {manifest_hash(manifest)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

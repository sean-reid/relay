import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_domain.acceptance import CheckDefinition
from relay_domain.events import Actor, ActorKind
from relay_store.local import LocalStore
from repo_fixture import Repo

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
PROOF_FILE = "Proofs/EvenAdd.lean"
HANDOFF = Path(__file__).parents[4] / "fixtures" / "handoffs" / "lean-proof"
TRUSTED = HANDOFF / "heldout" / "lean" / "trusted" / "EvenAdd.lean"
CANDIDATES = Path(__file__).parents[1] / "lean_candidates"


def lean(adapter: str, seconds: int, **fields: Any) -> CheckDefinition:
    values: dict[str, Any] = {
        "id": adapter.replace("_", "-"),
        "adapter": adapter,
        "version": 1,
        "environment": "lean@4.36.0",
        "timeout_seconds": seconds,
        "proof_file": "Proofs/A.lean",
    }
    if adapter == "lean_challenge":
        values |= {"target": "t/A.lean", "target_sha256": "a" * 64, "held_out": "heldout"}
    return CheckDefinition.model_validate(values | fields)


ALL = [
    lean("lean_build", 100),
    lean("lean_challenge", 200),
    lean("lean_axioms", 300, allowed_axioms=["propext"]),
    lean("lean_recheck", 400),
]


def candidate(name: str) -> str:
    return (CANDIDATES / f"{name}.lean").read_text(encoding="utf-8")


def fixture_checks(build_seconds: int | None = None, **challenge: Any) -> list[CheckDefinition]:
    """The four Lean checks of the fixture handoff, with the build time optionally replaced and
    the fields of `challenge` set on its challenge check, or dropped when None."""
    checks = json.loads((HANDOFF / "acceptance.json").read_text(encoding="utf-8"))["checks"]
    if build_seconds is not None:
        checks[0]["timeout_seconds"] = build_seconds
    for item in checks:
        if item["adapter"] == "lean_challenge":
            item.update({key: value for key, value in challenge.items() if value is not None})
            for key in [key for key, value in challenge.items() if value is None]:
                item.pop(key, None)
    return [CheckDefinition.model_validate(item) for item in checks]


def submit_lean_proof(repo: Repo, store: LocalStore) -> str:
    """Prepare and submit the lean-proof handoff over a checkout whose proof file is the sorry."""
    repo.write(PROOF_FILE, TRUSTED.read_text(encoding="utf-8"))
    repo.commit("add the statement")
    directory = repo.root / ".relay" / "handoffs" / "lean"
    shutil.copytree(HANDOFF, directory)
    (directory / "brief.md").write_text("# Goal\n\nProve even_add_even.\n")
    (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
    decision = {"id": "statement", "summary": "Keep the statement.", "status": "decided"}
    (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    prepared = prepare(directory, repo.root)
    assert prepared.ready, prepared.problems
    run_id = submit(directory, store, store, OWNER, T0).run.run_id
    shutil.rmtree(directory)
    return run_id

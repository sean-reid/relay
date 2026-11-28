import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, bundle_problems
from relay_domain.bundle import BundleFile
from relay_domain.held_out import held_out_problems, held_out_warnings
from relay_domain.manifest import RunManifest

HANDOFF = Path(__file__).parents[3] / "fixtures" / "handoffs" / "lean-proof"
TRUSTED = "heldout/lean/trusted/EvenAdd.lean"


def load() -> tuple[dict[str, Any], dict[str, Any]]:
    run = yaml.safe_load((HANDOFF / "run.yaml").read_text())
    checks = json.loads((HANDOFF / "acceptance.json").read_text())
    return run, checks


def problems(run: dict[str, Any], checks: dict[str, Any]) -> list[str]:
    return bundle_problems(
        RunManifest.model_validate(run), AcceptanceManifest.model_validate(checks)
    )


def check(checks: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(item for item in checks["checks"] if item["id"] == check_id)


def test_the_fixture_handoff_has_no_problems() -> None:
    assert problems(*load()) == []


@pytest.mark.parametrize(
    ("check_id", "change", "message"),
    [
        ("proof-builds", {"proof_file": None}, "needs a proof file"),
        ("proof-statement", {"held_out": None}, "needs a held-out trusted file"),
        ("proof-axioms", {"held_out": "heldout/lean"}, "not a command or challenge"),
        ("proof-statement", {"feedback_pattern": "x"}, "feedback pattern"),
    ],
)
def test_a_malformed_lean_check_is_refused(
    check_id: str, change: dict[str, Any], message: str
) -> None:
    _, checks = load()
    definition = check(checks, check_id) | change
    with pytest.raises(ValidationError, match=message):
        CheckDefinition.model_validate({k: v for k, v in definition.items() if v is not None})


def test_a_command_check_names_no_proof_file() -> None:
    with pytest.raises(ValidationError, match="needs a proof file"):
        CheckDefinition.model_validate(
            {
                "id": "tests",
                "adapter": "command",
                "version": 1,
                "environment": "shell@project",
                "argv": ["true"],
                "timeout_seconds": 5,
                "proof_file": "a.lean",
            }
        )


def test_a_proof_file_the_task_may_not_write_is_a_problem() -> None:
    run, checks = load()
    for item in checks["checks"]:
        item["proof_file"] = "Other/EvenAdd.lean"
    assert problems(run, checks) == [
        "task even-add may not write its proof file Other/EvenAdd.lean"
    ]


def test_lean_checks_of_one_task_agree_on_the_file_and_the_environment() -> None:
    run, checks = load()
    check(checks, "proof-axioms")["proof_file"] = "Proofs/Other.lean"
    check(checks, "proof-kernel")["environment"] = "lean@9.9.9"
    assert problems(run, checks) == [
        "the Lean checks of task even-add name different proof files",
        "the Lean checks of task even-add run in different environments",
    ]


def test_a_verifying_check_needs_a_challenge_beside_it() -> None:
    run, checks = load()
    run["tasks"][0]["kind"] = "code"
    del run["tasks"][0]["trusted_target"]
    checks["checks"] = [c for c in checks["checks"] if c["id"] != "proof-statement"]
    run["tasks"][0]["acceptance_checks"].remove("proof-statement")
    assert problems(run, checks) == [
        "task even-add needs exactly one challenge beside its verifying checks"
    ]


def files(**changes: str | None) -> list[BundleFile]:
    fixed = {TRUSTED: (HANDOFF / TRUSTED).read_bytes()}
    found = [BundleFile(path=TRUSTED, sha256=_sha(fixed[TRUSTED]), size=len(fixed[TRUSTED]))]
    for path, sha in changes.items():
        found.append(BundleFile(path=path, sha256=sha or "b" * 64, size=1))
    return found


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def held(run: dict[str, Any], checks: dict[str, Any], listed: list[BundleFile]) -> list[str]:
    return held_out_problems(
        RunManifest.model_validate(run), AcceptanceManifest.model_validate(checks), listed
    )


def test_a_challenge_holding_out_exactly_its_pinned_target_has_no_problems() -> None:
    run, checks = load()
    assert held(run, checks, files()) == []
    assert held_out_warnings(AcceptanceManifest.model_validate(checks)) == []


def test_a_challenge_with_another_file_beside_its_target_is_a_problem() -> None:
    run, checks = load()
    listed = files(**{"heldout/lean/extra.lean": None})
    assert held(run, checks, listed) == [
        "challenge check proof-statement must hold out exactly its target trusted/EvenAdd.lean"
    ]


def test_a_challenge_whose_target_is_not_in_its_directory_is_a_problem() -> None:
    run, checks = load()
    other = copy.deepcopy(checks)
    check(other, "proof-statement")["target"] = "trusted/Other.lean"
    run["tasks"][0]["trusted_target"] = "trusted/Other.lean"
    assert held(run, other, files()) == [
        "challenge check proof-statement must hold out exactly its target trusted/Other.lean"
    ]


def test_a_challenge_pinning_a_hash_the_bundle_does_not_have_is_a_problem() -> None:
    run, checks = load()
    check(checks, "proof-statement")["target_sha256"] = "c" * 64
    assert held(run, checks, files()) == [
        "challenge check proof-statement pins a hash that is not the bundle's trusted/EvenAdd.lean"
    ]

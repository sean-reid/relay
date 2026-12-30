import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from older_release import OldAcceptanceManifest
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
    found: dict[str, Any] = next(item for item in checks["checks"] if item["id"] == check_id)
    return found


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


def test_a_challenge_may_name_the_theorem_to_prove() -> None:
    _, checks = load()
    named = check(checks, "proof-statement") | {"theorem": "Even.add_even"}
    assert CheckDefinition.model_validate(named).theorem == "Even.add_even"


def test_a_challenge_that_names_no_theorem_stays_valid() -> None:
    run, checks = load()
    del check(checks, "proof-statement")["theorem"]
    assert problems(run, checks) == []
    assert CheckDefinition.model_validate(check(checks, "proof-statement")).theorem is None


@pytest.mark.parametrize("check_id", ["proof-builds", "proof-axioms", "proof-kernel"])
def test_only_a_challenge_names_a_theorem(check_id: str) -> None:
    _, checks = load()
    with pytest.raises(ValidationError, match="names a theorem but is not a challenge"):
        CheckDefinition.model_validate(check(checks, check_id) | {"theorem": "t"})


@pytest.mark.parametrize(
    "theorem",
    [
        "",
        "a b",
        "a\n",
        "x" * 513,
        "_root_.t",
        "a._b",
        "a..b",
        ".a",
        "a.",
        "«a»",
        "\ud800",
        "a\udfff",
    ],
)
def test_a_theorem_name_is_one_word_of_bounded_length(theorem: str) -> None:
    _, checks = load()
    with pytest.raises(ValidationError):
        CheckDefinition.model_validate(check(checks, "proof-statement") | {"theorem": theorem})


def test_a_release_from_before_the_theorem_field_refuses_a_challenge_that_names_a_theorem() -> None:
    _, checks = load()
    assert check(checks, "proof-statement")["theorem"] == "even_add_even"
    with pytest.raises(ValidationError) as refused:
        OldAcceptanceManifest.model_validate(checks)
    (found,) = refused.value.errors()
    assert found["type"] == "extra_forbidden"
    assert [str(part) for part in found["loc"]][-1] == "theorem"


def test_the_same_release_reads_a_challenge_that_names_none() -> None:
    _, checks = load()
    del check(checks, "proof-statement")["theorem"]
    assert OldAcceptanceManifest.model_validate(checks)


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
    check(checks, "proof-kernel")["environment"] = "shell@project"
    assert problems(run, checks) == [
        "check proof-kernel needs a Lean environment, not shell@project",
        "the Lean checks of task even-add name different proof files",
        "the Lean checks of task even-add run in different environments",
    ]


def test_a_proof_task_declares_all_four_checks() -> None:
    run, checks = load()
    run["tasks"][0]["acceptance_checks"].remove("proof-kernel")
    assert problems(run, checks) == ["proof task even-add lacks the checks lean_recheck"]


def test_any_lean_check_needs_a_challenge_beside_it() -> None:
    run, checks = load()
    run["tasks"][0]["kind"] = "code"
    del run["tasks"][0]["trusted_target"]
    checks["checks"] = [c for c in checks["checks"] if c["id"] != "proof-statement"]
    run["tasks"][0]["acceptance_checks"].remove("proof-statement")
    assert problems(run, checks) == [
        "task even-add has Lean checks and lacks the checks lean_challenge"
    ]


def test_any_lean_check_needs_all_four_whatever_the_task_kind() -> None:
    run, checks = load()
    run["tasks"][0]["kind"] = "code"
    del run["tasks"][0]["trusted_target"]
    run["tasks"][0]["acceptance_checks"] = ["proof-statement"]
    assert problems(run, checks) == [
        "task even-add has Lean checks and lacks the checks lean_axioms, lean_build, lean_recheck"
    ]


def test_a_task_has_at_most_one_check_of_each_lean_adapter() -> None:
    run, checks = load()
    checks["checks"].append(check(checks, "proof-axioms") | {"id": "proof-axioms-again"})
    run["tasks"][0]["acceptance_checks"].append("proof-axioms-again")
    assert problems(run, checks) == ["task even-add has more than one lean_axioms check"]


@pytest.mark.parametrize("axiom", ["sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler"])
def test_the_axioms_that_prove_nothing_cannot_be_allowed(axiom: str) -> None:
    _, checks = load()
    definition = check(checks, "proof-axioms") | {"allowed_axioms": ["propext", axiom]}
    with pytest.raises(ValidationError, match=f"allows {axiom}"):
        CheckDefinition.model_validate(definition)


def test_allowed_axioms_belong_to_the_axioms_check() -> None:
    _, checks = load()
    definition = check(checks, "proof-kernel") | {"allowed_axioms": ["propext"]}
    with pytest.raises(ValidationError, match="not an axioms check"):
        CheckDefinition.model_validate(definition)


def test_an_unknown_environment_is_a_problem_for_a_task_and_for_a_check() -> None:
    run, checks = load()
    run["tasks"][0]["environment"] = "node@20"
    check(checks, "proof-builds")["environment"] = "rust@project"
    found = problems(run, checks)
    assert "task even-add names the environment node@20, which does not exist" in found
    assert "check proof-builds names the environment rust@project, which does not exist" in found


def test_a_proof_task_in_the_shell_environment_is_a_problem() -> None:
    run, checks = load()
    run["tasks"][0]["environment"] = "shell@project"
    assert "task even-add needs a Lean environment, not shell@project" in problems(run, checks)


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


def second_task(run: dict[str, Any], checks: dict[str, Any], proof_file: str) -> None:
    """Add a copy of the proof task with its own check ids, on `proof_file`."""
    first = copy.deepcopy(run["tasks"][0])
    first["id"] = "even-add-2"
    first["acceptance_checks"] = [f"{c}-2" for c in first["acceptance_checks"]]
    first["writable_paths"] = [proof_file]
    run["tasks"].append(first)
    for item in list(checks["checks"]):
        copied = copy.deepcopy(item) | {"id": f"{item['id']}-2"}
        if "proof_file" in copied:
            copied["proof_file"] = proof_file
        checks["checks"].append(copied)


def test_two_tasks_cannot_name_the_same_proof_file() -> None:
    run, checks = load()
    second_task(run, checks, "Proofs/EvenAdd.lean")
    assert (
        "the Lean checks of tasks even-add and even-add-2 name the same proof file "
        "Proofs/EvenAdd.lean"
    ) in problems(run, checks)


def test_two_tasks_with_their_own_proof_files_share_nothing() -> None:
    run, checks = load()
    second_task(run, checks, "Proofs/Second.lean")
    assert not [p for p in problems(run, checks) if "same proof file" in p]


def test_a_check_two_tasks_both_require_names_its_proof_file_for_both() -> None:
    run, checks = load()
    run["tasks"].append(copy.deepcopy(run["tasks"][0]) | {"id": "again"})
    assert any("same proof file" in p for p in problems(run, checks))


@pytest.mark.parametrize(
    ("check_id", "field", "what"),
    [
        ("proof-builds", "proof_file", "proof file"),
        ("proof-statement", "target", "target"),
        ("proof-statement", "held_out", "held-out directory"),
    ],
)
@pytest.mark.parametrize("bad", [",", '"'])
def test_a_path_a_container_mount_cannot_carry_is_a_problem(
    check_id: str, field: str, what: str, bad: str
) -> None:
    run, checks = load()
    current = check(checks, check_id)[field]
    check(checks, check_id)[field] = current.replace("/", f"/a{bad}b", 1)
    assert (f"check {check_id} names a {what} with a comma, a quote or a line break") in problems(
        run, checks
    )

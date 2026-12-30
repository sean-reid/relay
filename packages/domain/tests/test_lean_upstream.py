"""The upstream files of a Lean challenge: what the contract and the bundle checks refuse."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, bundle_problems
from relay_domain.bundle import BundleFile
from relay_domain.held_out import held_out_problems
from relay_domain.manifest import RunManifest

HANDOFF = Path(__file__).parents[3] / "fixtures" / "handoffs" / "lean-proof"
DEFS = {"module": "Lib.Defs", "path": "Lib/Defs.lean", "sha256": "d" * 64}


def load() -> tuple[dict[str, Any], dict[str, Any]]:
    run = yaml.safe_load((HANDOFF / "run.yaml").read_text())
    checks = json.loads((HANDOFF / "acceptance.json").read_text())
    return run, checks


def challenge(checks: dict[str, Any], suffix: str = "") -> dict[str, Any]:
    found: dict[str, Any] = next(
        i for i in checks["checks"] if i["id"] == f"proof-statement{suffix}"
    )
    return found


def with_second_task(run: dict[str, Any], checks: dict[str, Any], depends: bool) -> None:
    """A second proof task on Proofs/Second.lean that imports the first one's file."""
    first = copy.deepcopy(run["tasks"][0])
    first["id"] = "second"
    first["acceptance_checks"] = [f"{c}-2" for c in first["acceptance_checks"]]
    first["writable_paths"] = ["Proofs/Second.lean"]
    if depends:
        first["depends_on"] = ["even-add"]
    run["tasks"].append(first)
    for item in list(checks["checks"]):
        copied = copy.deepcopy(item) | {"id": f"{item['id']}-2", "proof_file": "Proofs/Second.lean"}
        checks["checks"].append(copied)
    challenge(checks, "-2")["held_out"] = "heldout/second"


def problems(run: dict[str, Any], checks: dict[str, Any]) -> list[str]:
    return bundle_problems(
        RunManifest.model_validate(run), AcceptanceManifest.model_validate(checks)
    )


def test_a_challenge_may_list_fixed_files_and_an_owner() -> None:
    run, checks = load()
    with_second_task(run, checks, depends=True)
    owned = {
        "module": "Proofs.EvenAdd",
        "path": "Proofs/EvenAdd.lean",
        "sha256": challenge(checks)["target_sha256"],
        "owner": "even-add",
    }
    challenge(checks, "-2")["upstream"] = [DEFS, owned]
    assert problems(run, checks) == []


def test_only_a_challenge_lists_upstream_files() -> None:
    _, checks = load()
    other = next(i for i in checks["checks"] if i["id"] == "proof-axioms")
    with pytest.raises(ValidationError, match="not a challenge"):
        CheckDefinition.model_validate(other | {"upstream": [DEFS]})


def test_a_module_is_listed_once() -> None:
    _, checks = load()
    with pytest.raises(ValidationError, match="lists an upstream module twice"):
        CheckDefinition.model_validate(challenge(checks) | {"upstream": [DEFS, DEFS]})


def test_the_list_is_capped() -> None:
    _, checks = load()
    many = [
        {"module": f"Lib.M{n}", "path": f"Lib/M{n}.lean", "sha256": "d" * 64} for n in range(65)
    ]
    with pytest.raises(ValidationError, match="at most 64"):
        CheckDefinition.model_validate(challenge(checks) | {"upstream": many})


def test_an_unknown_key_in_an_entry_is_refused() -> None:
    _, checks = load()
    with pytest.raises(ValidationError, match="Extra inputs"):
        CheckDefinition.model_validate(challenge(checks) | {"upstream": [DEFS | {"x": 1}]})


@pytest.mark.parametrize("module", ["Mathlib.Extra", "Lean.Elab", "Cand.Proof", "Trusted.Target"])
def test_a_module_named_like_a_library_or_a_build_directory_is_refused(module: str) -> None:
    _, checks = load()
    entry = DEFS | {"module": module, "path": module.replace(".", "/") + ".lean"}
    with pytest.raises(ValidationError, match="module name the build can lay out"):
        CheckDefinition.model_validate(challenge(checks) | {"upstream": [entry]})


def test_a_task_that_may_write_a_fixed_file_is_a_problem() -> None:
    run, checks = load()
    run["tasks"][0]["writable_paths"] = ["Proofs/**"]
    challenge(checks)["upstream"] = [DEFS | {"path": "Proofs/Lib/Defs.lean", "module": "Lib.Defs"}]
    assert problems(run, checks) == [
        "task even-add may write Proofs/**, which covers upstream file Proofs/Lib/Defs.lean "
        "of task even-add, so it is not fixed"
    ]


def test_an_owner_the_task_does_not_depend_on_is_a_problem() -> None:
    run, checks = load()
    with_second_task(run, checks, depends=False)
    owned = {
        "module": "Proofs.EvenAdd",
        "path": "Proofs/EvenAdd.lean",
        "sha256": challenge(checks)["target_sha256"],
        "owner": "even-add",
    }
    challenge(checks, "-2")["upstream"] = [owned]
    assert problems(run, checks) == [
        "task second imports Proofs.EvenAdd, the proof file of task even-add, "
        "which it does not depend on"
    ]


def test_an_owner_whose_file_is_another_is_a_problem() -> None:
    run, checks = load()
    with_second_task(run, checks, depends=True)
    owned = {
        "module": "Proofs.Other",
        "path": "Proofs/Other.lean",
        "sha256": challenge(checks)["target_sha256"],
        "owner": "even-add",
    }
    challenge(checks, "-2")["upstream"] = [owned]
    assert problems(run, checks) == [
        "task second says Proofs/Other.lean is the proof file of task even-add, which it is not"
    ]


def test_an_owned_file_pinned_to_a_hash_that_is_not_the_owners_statement_is_a_problem() -> None:
    run, checks = load()
    with_second_task(run, checks, depends=True)
    owned = {
        "module": "Proofs.EvenAdd",
        "path": "Proofs/EvenAdd.lean",
        "sha256": "e" * 64,
        "owner": "even-add",
    }
    challenge(checks, "-2")["upstream"] = [owned]
    assert problems(run, checks) == [
        "task second pins Proofs/EvenAdd.lean to a hash that is not the trusted statement "
        "of task even-add"
    ]


def test_a_task_cannot_list_its_own_proof_file() -> None:
    run, checks = load()
    challenge(checks)["upstream"] = [
        DEFS | {"module": "Proofs.EvenAdd", "path": "Proofs/EvenAdd.lean"}
    ]
    assert problems(run, checks) == [
        "task even-add lists its own proof file Proofs/EvenAdd.lean as upstream"
    ]


def listed(run: dict[str, Any], checks: dict[str, Any], extra: dict[str, str]) -> list[str]:
    target = challenge(checks)
    files = [
        BundleFile(path="heldout/lean/trusted/EvenAdd.lean", sha256=target["target_sha256"], size=1)
    ]
    files += [BundleFile(path=f"heldout/lean/{k}", sha256=v, size=1) for k, v in extra.items()]
    return held_out_problems(
        RunManifest.model_validate(run), AcceptanceManifest.model_validate(checks), files
    )


def test_a_challenge_holds_out_its_target_and_the_trusted_copy_of_each_upstream_file() -> None:
    run, checks = load()
    challenge(checks)["upstream"] = [DEFS]
    copy_of = {"trusted/upstream/Lib/Defs.lean": "d" * 64}
    assert listed(run, checks, copy_of) == []


def test_a_challenge_without_the_copy_of_an_upstream_file_is_a_problem() -> None:
    run, checks = load()
    challenge(checks)["upstream"] = [DEFS]
    assert listed(run, checks, {}) == [
        "challenge check proof-statement must hold out exactly its target "
        "trusted/EvenAdd.lean and its upstream files"
    ]


def test_a_challenge_with_a_file_no_upstream_entry_names_is_a_problem() -> None:
    run, checks = load()
    challenge(checks)["upstream"] = [DEFS]
    extra = {
        "trusted/upstream/Lib/Defs.lean": "d" * 64,
        "trusted/upstream/Lib/Extra.lean": "d" * 64,
    }
    assert listed(run, checks, extra) == [
        "challenge check proof-statement must hold out exactly its target "
        "trusted/EvenAdd.lean and its upstream files"
    ]


def test_a_copy_that_is_not_the_pinned_one_is_a_problem() -> None:
    run, checks = load()
    challenge(checks)["upstream"] = [DEFS]
    assert listed(run, checks, {"trusted/upstream/Lib/Defs.lean": "f" * 64}) == [
        "challenge check proof-statement pins a hash that is not the bundle's "
        "trusted/upstream/Lib/Defs.lean"
    ]


@pytest.mark.parametrize(
    "path",
    [
        "../Lib/A.lean",
        "Lib/../A.lean",
        "/Lib/A.lean",
        "~/Lib/A.lean",
        "Lib\\A.lean",
        "Lib//A.lean",
        "./Lib/A.lean",
        ".git/Lib/A.lean",
        "C:/Lib/A.lean",
    ],
)
def test_a_path_that_leaves_the_tree_or_reaches_into_git_is_refused(path: str) -> None:
    _, checks = load()
    with pytest.raises(ValidationError):
        CheckDefinition.model_validate(challenge(checks) | {"upstream": [DEFS | {"path": path}]})

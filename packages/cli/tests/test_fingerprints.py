import hashlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relay_cli.prepare import prepare
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.fingerprint import check_fingerprints, task_fingerprints
from relay_domain.loading import load_json
from repo_fixture import Repo

TRUSTED = "heldout/lean/challenges/Reachability.lean"
HELD = "heldout/rust"
HIDDEN = f"{HELD}/tests/hidden.rs"

Edit = Callable[[Path], None]


def acceptance_edit(change: Callable[[dict[str, dict[str, Any]]], None]) -> Edit:
    def apply(handoff: Path) -> None:
        path = handoff / "acceptance.json"
        data = json.loads(path.read_text())
        change({check["id"]: check for check in data["checks"]})
        path.write_text(json.dumps(data))

    return apply


def hold_out(handoff: Path) -> None:
    acceptance_edit(lambda checks: checks["rust-tests"].update(held_out=HELD))(handoff)
    (handoff / HIDDEN).parent.mkdir(parents=True)
    (handoff / HIDDEN).write_text("assert!(reach());\n")


def rewrite_hidden(handoff: Path) -> None:
    (handoff / HIDDEN).write_text("assert!(!reach());\n")


def new_statement(handoff: Path) -> None:
    text = (handoff / TRUSTED).read_text() + "-- a changed statement\n"
    (handoff / TRUSTED).write_text(text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    acceptance_edit(lambda checks: checks["lean-challenge"].update(target_sha256=digest))(handoff)


def goal_of(task: str, goal: str) -> Edit:
    def apply(handoff: Path) -> None:
        path = handoff / "run.yaml"
        old = {
            "rust-implementation": "Implement the agreed finite-state reachability API.",
            "documentation": "Document the API",
        }[task]
        assert old in path.read_text()
        path.write_text(path.read_text().replace(old, goal, 1))

    return apply


def replaced(old: str, new: str) -> Edit:
    def apply(handoff: Path) -> None:
        path = handoff / "run.yaml"
        assert old in path.read_text()
        path.write_text(path.read_text().replace(old, new, 1))

    return apply


def measured(repo: Repo, handoff: Path, *edits: Edit) -> tuple[dict[str, str], dict[str, str]]:
    for edit in edits:
        edit(handoff)
    result = prepare(handoff, repo.root)
    assert result.problems == []
    assert result.manifest is not None
    assert result.index is not None
    acceptance = AcceptanceManifest.model_validate(
        load_json((handoff / result.manifest.acceptance.checks_manifest).read_text())
    )
    return (
        check_fingerprints(acceptance, result.index.files),
        task_fingerprints(result.manifest, acceptance, result.index.files),
    )


def changed(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {name for name in before if before[name] != after[name]}


def test_a_prepared_handoff_has_a_fingerprint_for_every_check_and_task_that_repeats(
    repo: Repo, handoff: Path
) -> None:
    checks, tasks = measured(repo, handoff)
    assert len(checks) == 7
    assert sorted(tasks) == ["documentation", "lean-proof", "rust-implementation"]
    assert len(set(checks.values())) == 7
    assert measured(repo, handoff) == (checks, tasks)


def test_one_argv_token_changes_its_check_and_the_task_that_requires_it(
    repo: Repo, handoff: Path
) -> None:
    checks, tasks = measured(repo, handoff)
    edit = acceptance_edit(lambda found: found["rust-tests"]["argv"].__setitem__(2, "--offline"))
    after_checks, after_tasks = measured(repo, handoff, edit)
    assert changed(checks, after_checks) == {"rust-tests"}
    assert changed(tasks, after_tasks) == {"rust-implementation", "documentation"}


def test_argv_order_decides_the_fingerprint(repo: Repo, handoff: Path) -> None:
    checks, _ = measured(repo, handoff)
    edit = acceptance_edit(lambda found: found["rust-tests"]["argv"].reverse())
    assert changed(checks, measured(repo, handoff, edit)[0]) == {"rust-tests"}


def test_one_held_out_byte_changes_the_check_that_holds_it(repo: Repo, handoff: Path) -> None:
    checks, tasks = measured(repo, handoff, hold_out)
    after_checks, after_tasks = measured(repo, handoff, rewrite_hidden)
    assert changed(checks, after_checks) == {"rust-tests"}
    assert changed(tasks, after_tasks) == {"rust-implementation", "documentation"}


def test_one_protected_path_changes_its_check(repo: Repo, handoff: Path) -> None:
    checks, _ = measured(repo, handoff)
    edit = acceptance_edit(
        lambda found: found["claim-map"]["protected_paths"].append("fixtures/**")
    )
    assert changed(checks, measured(repo, handoff, edit)[0]) == {"claim-map"}


def test_protected_paths_in_another_order_change_nothing(repo: Repo, handoff: Path) -> None:
    both = acceptance_edit(
        lambda found: found["claim-map"]["protected_paths"].extend(["fixtures/**", "data/**"])
    )
    checks, tasks = measured(repo, handoff, both)
    reordered = acceptance_edit(lambda found: found["claim-map"]["protected_paths"].reverse())
    assert measured(repo, handoff, reordered) == (checks, tasks)


def test_the_lean_trusted_statement_changes_its_check_and_the_proof_task_downstream(
    repo: Repo, handoff: Path
) -> None:
    checks, tasks = measured(repo, handoff)
    after_checks, after_tasks = measured(repo, handoff, new_statement)
    assert changed(checks, after_checks) == {"lean-challenge"}
    assert changed(tasks, after_tasks) == {"lean-proof", "documentation"}


def test_a_dependency_goal_changes_the_task_that_depends_on_it_and_no_check(
    repo: Repo, handoff: Path
) -> None:
    checks, tasks = measured(repo, handoff)
    edit = goal_of("rust-implementation", "Implement the reachability API.")
    after_checks, after_tasks = measured(repo, handoff, edit)
    assert after_checks == checks
    assert changed(tasks, after_tasks) == {"rust-implementation", "documentation"}


def test_a_budget_or_route_policy_change_keeps_every_fingerprint(repo: Repo, handoff: Path) -> None:
    before = measured(repo, handoff)
    budget = replaced('model_budget_usd: "4.00"', 'model_budget_usd: "3.00"')
    route = replaced("route_policy: standard-code@1", "route_policy: grounded-writing@1")
    assert measured(repo, handoff, budget, route) == before


def test_a_task_without_dependents_changes_only_itself(repo: Repo, handoff: Path) -> None:
    _, tasks = measured(repo, handoff)
    _, after = measured(repo, handoff, goal_of("documentation", "Write down the API"))
    assert changed(tasks, after) == {"documentation"}


SECOND = f"{HELD}/tests/second.rs"


def hold_two(handoff: Path) -> None:
    hold_out(handoff)
    (handoff / SECOND).write_text("assert!(second());\n")


def renamed_held_file(handoff: Path) -> None:
    (handoff / SECOND).rename(handoff / f"{HELD}/tests/moved.rs")


def swapped_held_files(handoff: Path) -> None:
    first, second = (handoff / HIDDEN), (handoff / SECOND)
    one, two = first.read_text(), second.read_text()
    first.write_text(two)
    second.write_text(one)


def test_renaming_a_held_out_file_changes_its_check(repo: Repo, handoff: Path) -> None:
    checks, _ = measured(repo, handoff, hold_two)
    assert changed(checks, measured(repo, handoff, renamed_held_file)[0]) == {"rust-tests"}


def test_swapping_the_contents_of_two_held_out_files_changes_their_check(
    repo: Repo, handoff: Path
) -> None:
    checks, _ = measured(repo, handoff, hold_two)
    assert changed(checks, measured(repo, handoff, swapped_held_files)[0]) == {"rust-tests"}


def swap_adapters(found: dict[str, dict[str, Any]]) -> None:
    found["lean-build"]["adapter"], found["lean-recheck"]["adapter"] = (
        found["lean-recheck"]["adapter"],
        found["lean-build"]["adapter"],
    )


def other_proof_file(found: dict[str, dict[str, Any]]) -> None:
    for name in ("lean-build", "lean-challenge", "lean-axioms", "lean-recheck"):
        found[name]["proof_file"] = "Formal/Other.lean"


def other_target(handoff: Path) -> None:
    moved = handoff / "heldout/lean/challenges/Moved.lean"
    shutil.move(handoff / TRUSTED, moved)
    acceptance_edit(lambda found: found["lean-challenge"].update(target="challenges/Moved.lean"))(
        handoff
    )
    replaced(
        "trusted_target: challenges/Reachability.lean", "trusted_target: challenges/Moved.lean"
    )(handoff)


def other_held_directory(handoff: Path) -> None:
    shutil.move(handoff / HELD, handoff / "heldout/elsewhere")
    acceptance_edit(lambda found: found["rust-tests"].update(held_out="heldout/elsewhere"))(handoff)


DEFS = "import Mathlib\n\ndef double (n : Nat) : Nat := n + n\n"


def add_upstream(handoff: Path) -> None:
    (handoff.parents[2] / "Lib").mkdir()
    (handoff.parents[2] / "Lib/Defs.lean").write_text(DEFS)
    held = handoff / "heldout/lean/trusted/upstream/Lib"
    held.mkdir(parents=True)
    (held / "Defs.lean").write_text(DEFS)
    item = {
        "module": "Lib.Defs",
        "path": "Lib/Defs.lean",
        "sha256": hashlib.sha256(DEFS.encode()).hexdigest(),
    }
    acceptance_edit(lambda found: found["lean-challenge"].update(upstream=[item]))(handoff)


CHECK_MUTATIONS: dict[str, tuple[Edit, str]] = {
    "environment": (
        acceptance_edit(lambda f: f["claim-map"].update(environment="generic@1")),
        "claim-map",
    ),
    "timeout_seconds": (
        acceptance_edit(lambda f: f["claim-map"].update(timeout_seconds=301)),
        "claim-map",
    ),
    "version": (acceptance_edit(lambda f: f["claim-map"].update(version=2)), "claim-map"),
    "adapter": (acceptance_edit(swap_adapters), "lean-build"),
    "argv": (acceptance_edit(lambda f: f["claim-map"]["argv"].append("x")), "claim-map"),
    "target": (other_target, "lean-challenge"),
    "allowed_axioms": (
        acceptance_edit(lambda f: f["lean-axioms"]["allowed_axioms"].append("Other.axiom")),
        "lean-axioms",
    ),
    "theorem": (
        acceptance_edit(lambda f: f["lean-challenge"].update(theorem="reach_closed")),
        "lean-challenge",
    ),
    "upstream": (add_upstream, "lean-challenge"),
    "proof_file": (acceptance_edit(other_proof_file), "lean-build"),
    "required_outputs": (
        acceptance_edit(lambda f: f["docs-build"]["required_outputs"].append("docs/api.md")),
        "docs-build",
    ),
    "protected_paths": (
        acceptance_edit(lambda f: f["claim-map"]["protected_paths"].append("data/**")),
        "claim-map",
    ),
    "held_out": (other_held_directory, "rust-tests"),
}


@pytest.mark.parametrize("name", sorted(CHECK_MUTATIONS))
def test_each_field_that_decides_a_check_moves_its_fingerprint(
    repo: Repo, handoff: Path, name: str
) -> None:
    edit, moved = CHECK_MUTATIONS[name]
    setup = hold_out if name == "held_out" else (lambda _: None)
    checks, _ = measured(repo, handoff, setup)
    assert moved in changed(checks, measured(repo, handoff, edit)[0])


def kind_of_documentation(handoff: Path) -> None:
    path = handoff / "run.yaml"
    text = path.read_text()
    old = "    kind: documentation\n"
    assert old in text
    path.write_text(text.replace(old, "    kind: code\n", 1))


TASK_MUTATIONS: dict[str, tuple[Edit, str]] = {
    "writable_paths": (
        replaced('writable_paths: ["docs/**", "paper/**"]', 'writable_paths: ["docs/**"]'),
        "documentation",
    ),
    "trusted_target": (other_target, "lean-proof"),
    "kind": (kind_of_documentation, "documentation"),
    "depends_on": (
        replaced(
            "    depends_on: [rust-implementation, lean-proof]",
            "    depends_on: [rust-implementation]",
        ),
        "documentation",
    ),
    "acceptance_checks": (
        replaced("acceptance_checks: [docs-build, claim-map]", "acceptance_checks: [claim-map]"),
        "documentation",
    ),
    "goal": (goal_of("documentation", "Write down the API"), "documentation"),
}


@pytest.mark.parametrize("name", sorted(TASK_MUTATIONS))
def test_each_field_that_decides_a_task_moves_its_fingerprint(
    repo: Repo, handoff: Path, name: str
) -> None:
    edit, moved = TASK_MUTATIONS[name]
    _, tasks = measured(repo, handoff)
    assert moved in changed(tasks, measured(repo, handoff, edit)[1])


def with_feedback(handoff: Path) -> None:
    hold_out(handoff)
    acceptance_edit(
        lambda f: f["rust-tests"].update(feedback_pattern="case-[0-9]+: expected [0-9]+")
    )(handoff)


EXCLUDED: dict[str, Edit] = {
    "feedback_pattern": acceptance_edit(
        lambda f: f["rust-tests"].update(feedback_pattern="other [0-9]+")
    ),
    "feedback_shows_output": acceptance_edit(
        lambda f: f["rust-tests"].update(feedback_shows_output=True)
    ),
    "regression_guard": acceptance_edit(lambda f: f["claim-map"].update(regression_guard=True)),
    "model_budget_usd": replaced('model_budget_usd: "4.00"', 'model_budget_usd: "3.00"'),
    "route_policy": replaced("route_policy: grounded-writing@1", "route_policy: standard-code@1"),
    "change_type": replaced(
        "    kind: documentation\n", "    kind: documentation\n    change_type: docs\n"
    ),
    "task environment": replaced(
        '    environment: shell@project\n    goal: "Document',
        '    environment: generic@1\n    goal: "Document',
    ),
}


@pytest.mark.parametrize("name", sorted(EXCLUDED))
def test_a_field_that_does_not_decide_acceptance_leaves_every_fingerprint(
    repo: Repo, handoff: Path, name: str
) -> None:
    before = measured(repo, handoff, with_feedback)
    assert measured(repo, handoff, EXCLUDED[name]) == before

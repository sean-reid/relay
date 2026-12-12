import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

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

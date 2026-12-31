import hashlib
from pathlib import Path
from typing import Any

import pytest
from policy_fixture import on_current_policies
from test_init import manifest_of, run_init, task, write_spec
from test_init import origin as origin

from relay_cli.init import initialize
from relay_cli.init_spec import TaskSpec
from relay_cli.prepare import prepare
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.lean_checks import PROOF_SUFFIXES
from relay_domain.loading import load_json, load_yaml
from repo_fixture import Repo

LEAN_PROOF = Path(__file__).parents[3] / "fixtures" / "handoffs" / "lean-proof"
STATEMENT = (LEAN_PROOF / "heldout/lean/trusted/EvenAdd.lean").read_text()
PROOF = "Proofs/EvenAdd.lean"


def proof_task(name: str = "even-add", **fields: Any) -> dict[str, Any]:
    return {
        "id": name,
        "kind": "lean_proof",
        "proof_file": PROOF,
        "theorem": "even_add_even",
    } | fields


def lean_repo(origin: Repo, text: str = STATEMENT, path: str = PROOF) -> Repo:
    origin.write(path, text)
    origin.commit("add the statement")
    return origin


def acceptance_of(out: Path) -> dict[str, Any]:
    return {c["id"]: c for c in load_json((out / "acceptance.json").read_text())["checks"]}


def test_a_spec_that_states_the_lean_fixture_gives_its_manifests(
    origin: Repo, tmp_path: Path
) -> None:
    fixture = load_yaml((LEAN_PROOF / "run.yaml").read_text())
    expected = load_json((LEAN_PROOF / "acceptance.json").read_text())
    (item,) = fixture["tasks"]
    spec = {
        "project_id": fixture["project_id"],
        "target_branch": fixture["source"]["target_branch"],
        "publication": fixture["policy"]["publication"],
        "deadline_hours": fixture["execution"]["deadline_hours"],
        "checks": [],
        "tasks": [
            proof_task(
                item["id"],
                goal=item["goal"],
                tier="standard",
                budget_usd=item["model_budget_usd"],
            )
        ],
    }
    out, result = run_init(tmp_path, lean_repo(origin), **spec)
    assert result.problems == []

    made = load_yaml((out / "run.yaml").read_text())
    ids = {
        f"even-add-{name}": f"proof-{name}" for name in ("builds", "statement", "axioms", "kernel")
    }
    (task_made,) = made["tasks"]
    task_made["acceptance_checks"] = [ids[name] for name in task_made["acceptance_checks"]]
    for key in ("project_id", "brief", "context", "policy", "tasks", "acceptance"):
        assert made[key] == on_current_policies(fixture)[key], key
    head = origin.git("rev-parse", "HEAD")
    assert made["source"] == fixture["source"] | {"repository": "acme/project", "commit": head}
    assert made["budget"] == {
        "total_usd": "3.20",
        "model_usd": "1.20",
        "compute_usd": "0.50",
        "other_usd": "0.50",
        "verification_model_reserve_usd": "0.20",
    }
    assert made["execution"] == {"max_parallel_tasks": 1, "deadline_hours": 24}
    assert fixture["execution"] == made["execution"] | {
        "max_attempt_hours": 1,
        "max_infrastructure_retries": 1,
        "max_semantic_attempts_per_task": 2,
    }
    got = load_json((out / "acceptance.json").read_text())
    for check in got["checks"]:
        check["id"] = ids[check["id"]]
        if "held_out" in check:
            assert check["held_out"] == "heldout/even-add"
            check["held_out"] = "heldout/lean"
    assert AcceptanceManifest.model_validate(got) == AcceptanceManifest.model_validate(expected)
    assert (out / "heldout/even-add/trusted/EvenAdd.lean").read_text() == STATEMENT


def test_a_proof_task_needs_only_its_file_and_theorem(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, lean_repo(origin), tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == []
    manifest = manifest_of(out)
    (made,) = manifest.tasks
    assert made.environment == "lean@4.36.0"
    assert made.writable_paths == (PROOF,)
    assert made.trusted_target == "trusted/EvenAdd.lean"
    assert made.route_policy == "small-code@2"
    assert (
        made.goal
        == f"Replace the sorry in {PROOF} with a proof of even_add_even, leaving the statement as given."
    )
    assert str(made.model_budget_usd) == "1.00"
    assert manifest.execution.max_parallel_tasks == 1
    assert made.acceptance_checks[-4:] == (
        "even-add-builds",
        "even-add-statement",
        "even-add-axioms",
        "even-add-kernel",
    )


CHECK_ANY = {"id": "other", "argv": ["true"], "timeout_seconds": 5}


def test_the_default_timeouts_are_600_for_the_build_and_1500_for_the_verify_checks(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, lean_repo(origin), tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == []
    found = {n: acceptance_of(out)[f"even-add-{n}"]["timeout_seconds"] for n in PROOF_SUFFIXES}
    assert found == {"builds": 600, "statement": 1500, "axioms": 1500, "kernel": 1500}


def test_the_derived_checks_carry_the_hash_the_timeouts_and_the_environment(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(
        tmp_path,
        lean_repo(origin),
        tasks=[proof_task(tier="top", build_timeout_seconds=1800, check_timeout_seconds=1200)],
        checks=[CHECK_ANY],
    )
    assert result.problems == []
    checks = acceptance_of(out)
    digest = hashlib.sha256(STATEMENT.encode()).hexdigest()
    assert checks["even-add-statement"] == {
        "id": "even-add-statement",
        "adapter": "lean_challenge",
        "version": 1,
        "environment": "lean@4.36.0",
        "timeout_seconds": 1200,
        "proof_file": PROOF,
        "target": "trusted/EvenAdd.lean",
        "target_sha256": digest,
        "theorem": "even_add_even",
        "held_out": "heldout/even-add",
    }
    assert checks["even-add-builds"]["timeout_seconds"] == 1800
    assert checks["even-add-axioms"]["allowed_axioms"] == [
        "propext",
        "Classical.choice",
        "Quot.sound",
    ]
    assert {checks[f"even-add-{n}"]["environment"] for n in ("builds", "axioms", "kernel")} == {
        "lean@4.36.0"
    }
    assert manifest_of(out).tasks[0].route_policy == "top-code@2"
    assert str(manifest_of(out).budget.model_usd) == "14.40"


def test_a_proof_handoff_goes_through_prepare_without_a_toolchain(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, lean_repo(origin), tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == []
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.ready
    assert prepared.index is not None
    assert "heldout/even-add/trusted/EvenAdd.lean" in [e.path for e in prepared.index.files]


COMMIT_FIRST = (
    f"task even-add: proof file {PROOF} differs from HEAD or is untracked; "
    "commit it first, because the statement init trusts is the one at HEAD"
)


def test_a_proof_file_that_differs_from_head_in_the_working_tree_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    lean_repo(origin)
    origin.write(PROOF, STATEMENT.replace("sorry", "exact ⟨by simpa using ha.add hb, by omega⟩"))
    out, result = run_init(tmp_path, origin, tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == [COMMIT_FIRST]
    assert not out.exists()


def test_a_proof_file_that_differs_from_head_in_the_index_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    lean_repo(origin)
    origin.write(PROOF, STATEMENT + "\n-- staged\n")
    origin.git("add", PROOF)
    _, result = run_init(tmp_path, origin, tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == [COMMIT_FIRST]


def test_an_untracked_proof_file_is_refused(origin: Repo, tmp_path: Path) -> None:
    origin.write(PROOF, STATEMENT)
    out, result = run_init(tmp_path, origin, tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == [COMMIT_FIRST]
    assert not out.exists()


def test_a_proof_file_that_is_a_symlink_at_head_is_refused(origin: Repo, tmp_path: Path) -> None:
    origin.write("Real.lean", STATEMENT)
    (origin.root / "Proofs").mkdir()
    (origin.root / PROOF).symlink_to("../Real.lean")
    origin.commit("link the statement")
    out, result = run_init(tmp_path, origin, tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == [f"task even-add: proof file {PROOF} is not a regular file at HEAD"]
    assert not out.exists()


def test_two_proof_tasks_and_a_code_task_share_one_spec(origin: Repo, tmp_path: Path) -> None:
    other = STATEMENT.replace("even_add_even", "even_mul_even")
    lean_repo(origin)
    lean_repo(origin, other, "Other/EvenMul.lean")
    tasks = [
        proof_task("one"),
        proof_task("two", proof_file="Other/EvenMul.lean", theorem="even_mul_even"),
        task("api", checks=["other"]),
    ]
    out, result = run_init(tmp_path, origin, tasks=tasks, checks=[CHECK_ANY])
    assert result.problems == []
    assert (out / "heldout/one/trusted/EvenAdd.lean").read_text() == STATEMENT
    assert (out / "heldout/two/trusted/EvenMul.lean").read_text() == other
    assert prepare(out, origin.root).ready


def test_two_proof_files_with_one_name_cannot_share_a_trusted_path(
    origin: Repo, tmp_path: Path
) -> None:
    lean_repo(origin)
    lean_repo(origin, STATEMENT.replace("even_add_even", "even_mul_even"), "Other/EvenAdd.lean")
    two = proof_task("two", proof_file="Other/EvenAdd.lean", theorem="even_mul_even")
    out, result = run_init(tmp_path, origin, tasks=[proof_task("one"), two])
    assert result.problems == [
        "checks one-statement and two-statement land different content at trusted/EvenAdd.lean"
    ]
    assert not out.exists()


def test_the_same_proof_spec_twice_gives_identical_bytes(origin: Repo, tmp_path: Path) -> None:
    lean_repo(origin)
    spec = write_spec(tmp_path / "spec", tasks=[proof_task()], checks=[CHECK_ANY])
    first, second = tmp_path / "one", tmp_path / "two"
    assert initialize(spec, first, origin.root).problems == []
    assert initialize(spec, second, origin.root).problems == []
    names = sorted(p.relative_to(first) for p in first.rglob("*") if p.is_file())
    assert names == sorted(p.relative_to(second) for p in second.rglob("*") if p.is_file())
    for name in names:
        if name.name != "authoring-state.json":
            assert (first / name).read_bytes() == (second / name).read_bytes()


def test_a_proof_file_without_a_sorry_is_refused(origin: Repo, tmp_path: Path) -> None:
    lean_repo(origin, STATEMENT.replace("sorry", "exact ⟨by simpa using ha.add hb, by omega⟩"))
    out, result = run_init(tmp_path, origin, tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == [
        f"task even-add: {PROOF} at HEAD has no theorem even_add_even left to sorry; "
        "the public theorems it leaves to sorry are none"
    ]
    assert not out.exists()


def test_a_proof_file_without_the_named_theorem_is_refused(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(
        tmp_path, lean_repo(origin), tasks=[proof_task(theorem="odd_add")], checks=[CHECK_ANY]
    )
    assert result.problems == [
        f"task even-add: {PROOF} at HEAD has no theorem odd_add left to sorry; "
        "the public theorems it leaves to sorry are even_add_even"
    ]
    assert not out.exists()


def test_a_proof_file_missing_at_head_is_refused(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == [f"task even-add: proof file {PROOF} is not a regular file at HEAD"]
    assert not out.exists()


def test_a_proof_task_that_may_not_write_its_proof_file_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(
        tmp_path,
        lean_repo(origin),
        tasks=[proof_task(writable_paths=["Other/**"])],
        checks=[CHECK_ANY],
    )
    assert result.problems == [f"task even-add may not write its proof file {PROOF}"]
    assert not out.exists()


def test_a_proof_task_that_may_write_the_trusted_target_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(
        tmp_path,
        lean_repo(origin),
        tasks=[proof_task(writable_paths=[PROOF, "trusted/**"])],
        checks=[CHECK_ANY],
    )
    assert any("trusted target" in problem for problem in result.problems), result.problems
    assert not out.exists()


def test_a_proof_task_without_its_theorem_is_refused_by_name(origin: Repo, tmp_path: Path) -> None:
    spec = proof_task()
    del spec["theorem"]
    _, result = run_init(tmp_path, lean_repo(origin), tasks=[spec], checks=[CHECK_ANY])
    assert any("needs proof_file and theorem" in problem for problem in result.problems)


def test_a_code_task_cannot_carry_a_proof_file(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, tasks=[task(proof_file=PROOF)])
    assert any("belong to lean_proof tasks" in problem for problem in result.problems)


def test_a_derived_check_id_cannot_be_taken_by_a_listed_check(origin: Repo, tmp_path: Path) -> None:
    taken = CHECK_ANY | {"id": "even-add-builds"}
    _, result = run_init(tmp_path, lean_repo(origin), tasks=[proof_task()], checks=[taken])
    assert any("duplicate check id even-add-builds" in problem for problem in result.problems)


def test_prepare_orders_files_by_path_string_when_one_task_id_prefixes_another(
    origin: Repo, tmp_path: Path
) -> None:
    for name in ("a-b", "a-b-c"):
        origin.write(f"Proofs/{name}.lean", STATEMENT)
    origin.commit("add the statements")
    tasks = [proof_task(name, proof_file=f"Proofs/{name}.lean") for name in ("a-b", "a-b-c")]
    out, result = run_init(tmp_path, origin, tasks=tasks, checks=[CHECK_ANY])
    assert result.problems == []
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.ready
    assert prepared.index is not None
    paths = [entry.path for entry in prepared.index.files]
    assert paths == sorted(paths)
    assert "heldout/a-b-c/trusted/a-b-c.lean" in paths


SPACE = "import Mathlib\n\nnamespace Space\ntheorem t : 1 = 1 := by\n  sorry\nend Space\n"
TWO = (
    "import Mathlib\n\nnamespace A\ntheorem t : 1 = 1 := by\n  sorry\nend A\n"
    "namespace B\ntheorem t : 1 = 1 := by\n  sorry\nend B\n"
)


@pytest.mark.parametrize("written", ["t", "Space.t"])
def test_the_challenge_names_the_theorem_by_the_full_name_of_the_statement(
    origin: Repo, tmp_path: Path, written: str
) -> None:
    out, result = run_init(
        tmp_path,
        lean_repo(origin, SPACE),
        tasks=[proof_task(theorem=written)],
        checks=[CHECK_ANY],
    )
    assert result.problems == []
    assert acceptance_of(out)["even-add-statement"]["theorem"] == "Space.t"


def test_a_name_that_fits_two_theorems_of_the_statement_is_refused_until_it_is_in_full(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(
        tmp_path, lean_repo(origin, TWO), tasks=[proof_task(theorem="t")], checks=[CHECK_ANY]
    )
    assert result.problems == [
        f"task even-add: t names more than one theorem of {PROOF}: A.t, B.t; name it in full"
    ]
    assert not out.exists()


def test_a_full_name_picks_one_of_two_theorems_with_the_same_ending(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(
        tmp_path, lean_repo(origin, TWO), tasks=[proof_task(theorem="B.t")], checks=[CHECK_ANY]
    )
    assert result.problems == []
    assert acceptance_of(out)["even-add-statement"]["theorem"] == "B.t"


@pytest.mark.parametrize("theorem", ["_root_.t", "a..b", "«t»", "t.", ".t", "a b", "t\n", "\ud800"])
def test_a_theorem_name_the_challenge_could_not_carry_is_refused_by_the_spec(
    origin: Repo, tmp_path: Path, theorem: str
) -> None:
    with pytest.raises(ValueError, match="theorem"):
        TaskSpec.model_validate(proof_task(theorem=theorem))


def test_a_source_and_instances_land_on_the_statement_check_only(
    origin: Repo, tmp_path: Path
) -> None:
    task_spec = proof_task(
        source="The sum of two even numbers is even.",
        instances=[{"args": "2 4"}, {"args": "1 3", "expect": False}],
    )
    out, result = run_init(tmp_path, lean_repo(origin), tasks=[task_spec], checks=[CHECK_ANY])
    assert result.problems == []
    made = acceptance_of(out)
    assert made["even-add-statement"]["source"] == "The sum of two even numbers is even."
    assert made["even-add-statement"]["instances"] == [
        {"args": "2 4", "expect": True},
        {"args": "1 3", "expect": False},
    ]
    for name in ("builds", "axioms", "kernel"):
        assert "source" not in made[f"even-add-{name}"]
        assert "instances" not in made[f"even-add-{name}"]


def test_instances_on_a_code_task_are_refused(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, tasks=[task(instances=[{"args": "1"}])])
    assert any("source and instances belong to a proof task" in p for p in result.problems)


def test_an_instance_must_fit_on_one_line(origin: Repo, tmp_path: Path) -> None:
    bad = proof_task(instances=[{"args": "1\n2"}])
    _, result = run_init(tmp_path, lean_repo(origin), tasks=[bad], checks=[CHECK_ANY])
    assert result.problems


def test_a_proof_task_that_may_split_reaches_the_manifest_with_the_paths_its_lemmas_need(
    origin: Repo, tmp_path: Path
) -> None:
    task_spec = proof_task(may_split=True, writable_paths=["Proofs/**"])
    out, result = run_init(tmp_path, lean_repo(origin), tasks=[task_spec], checks=[CHECK_ANY])
    assert result.problems == []
    manifest = manifest_of(out)
    assert manifest.schema_version == "1.1"
    assert manifest.tasks[0].may_split is True
    assert manifest.tasks[0].writable_paths == ("Proofs/**",)
    assert prepare(out, origin.root).ready


def test_a_proof_task_that_may_not_split_keeps_the_first_schema_version(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, lean_repo(origin), tasks=[proof_task()], checks=[CHECK_ANY])
    assert result.problems == []
    assert manifest_of(out).schema_version == "1.0"
    assert "may_split" not in (out / "run.yaml").read_text()


def test_only_a_proof_task_may_split(origin: Repo, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="may_split belongs to a proof task"):
        TaskSpec.model_validate(
            {
                "id": "api",
                "kind": "code",
                "goal": "g",
                "writable_paths": ["a"],
                "checks": ["c"],
                "may_split": True,
            }
        )

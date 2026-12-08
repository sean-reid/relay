import hashlib
import json
from pathlib import Path

import pytest

from relay_cli.prepare import prepare
from repo_fixture import Repo

TRUSTED = "heldout/lean/challenges/Reachability.lean"
HEAD = "import Mathlib\n\n"


def trust(handoff: Path, text: str) -> None:
    """Replace the trusted file and the hash the challenge pins."""
    (handoff / TRUSTED).write_text(text)
    path = handoff / "acceptance.json"
    data = json.loads(path.read_text())
    for check in data["checks"]:
        if check["id"] == "lean-challenge":
            check["target_sha256"] = hashlib.sha256(text.encode()).hexdigest()
    path.write_text(json.dumps(data))


def name_theorem(handoff: Path, theorem: str) -> None:
    path = handoff / "acceptance.json"
    data = json.loads(path.read_text())
    for check in data["checks"]:
        if check["id"] == "lean-challenge":
            check["theorem"] = theorem
    path.write_text(json.dumps(data))


def refused(repo: Repo, handoff: Path) -> list[str]:
    result = prepare(handoff, repo.root)
    assert not result.ready
    return result.problems


def test_a_trusted_file_with_a_public_sorry_theorem_prepares(repo: Repo, handoff: Path) -> None:
    trust(handoff, HEAD + "theorem t : 1 = 1 := by\n  sorry\n")
    assert prepare(handoff, repo.root).problems == []


@pytest.mark.parametrize(
    "text",
    [
        HEAD + "theorem t : 1 = 1 := rfl\n",
        HEAD + "def t : Nat := 1\n-- sorry\n",
        HEAD + "private theorem t : 1 = 1 := by\n  sorry\n",
        "-- nothing here\n",
        HEAD + "theorem t : 1 = 1 := rfl\n-- sorry\n",
        HEAD + "theorem t : 1 = 1 := rfl\n/- sorry -/\n",
        HEAD + "theorem t : 1 = 1 := rfl /- a /- nested sorry -/ still a comment -/\n",
        HEAD + 'theorem t : 1 = 1 := by\n  have _ := "sorry"\n  rfl\n',
        HEAD + "/- theorem t : 1 = 1 := by\n  sorry -/\n",
        HEAD + "theorem t : 1 = 1 := by\n  sorry_not_a_word\n",
        HEAD + "theorem t : 1 = 1 := by\n  trivial\n\ntheorem u : 2 = 2 := rfl\n-- sorry\n",
    ],
)
def test_a_trusted_file_without_a_public_theorem_left_to_sorry_is_a_fault_of_the_handoff(
    repo: Repo, handoff: Path, text: str
) -> None:
    trust(handoff, text)
    assert refused(repo, handoff) == [
        f"the trusted file {TRUSTED} of check lean-challenge has no public theorem proved by sorry"
    ]


@pytest.mark.parametrize(
    "text",
    [
        HEAD + "theorem t : 1 = 1 := by sorry\n",
        HEAD + "/-- A claim. -/\ntheorem t : 1 = 1 := by\n  sorry\n",
        HEAD + "/- a block -/ -- and a line\ntheorem t (h : 1 = 1) : 1 = 1 := sorry\n",
        HEAD + "theorem t : 1 = 1 := rfl\n\ntheorem u : 2 = 2 := by\n  sorry\n",
        HEAD + "@[simp] protected theorem t : 1 = 1 := by\n  sorry\n",
    ],
)
def test_a_theorem_whose_whole_proof_is_sorry_is_found_however_it_is_written(
    repo: Repo, handoff: Path, text: str
) -> None:
    trust(handoff, text)
    assert prepare(handoff, repo.root).problems == []


def test_a_trusted_theorem_with_a_quoted_name_is_refused(repo: Repo, handoff: Path) -> None:
    trust(handoff, HEAD + "theorem «a.b» : 1 = 1 := by\n  sorry\n")
    assert refused(repo, handoff) == [
        f"the trusted file {TRUSTED} of check lean-challenge names a theorem with a quoted name, "
        "which cannot be told from a dotted one"
    ]


@pytest.mark.parametrize("theorem", ["t", "Space.t", "Outer.Space.t"])
def test_a_challenge_may_name_a_theorem_the_trusted_file_leaves_to_sorry(
    repo: Repo, handoff: Path, theorem: str
) -> None:
    trust(handoff, HEAD + "namespace Space\ntheorem t : 1 = 1 := by\n  sorry\nend Space\n")
    name_theorem(handoff, theorem)
    assert prepare(handoff, repo.root).problems == []


@pytest.mark.parametrize("theorem", ["u", "s", "Space.u"])
def test_a_challenge_that_names_a_theorem_the_trusted_file_does_not_leave_to_sorry_is_refused(
    repo: Repo, handoff: Path, theorem: str
) -> None:
    trust(handoff, HEAD + "theorem t : 1 = 1 := by\n  sorry\n\ntheorem s : 2 = 2 := rfl\n")
    name_theorem(handoff, theorem)
    assert refused(repo, handoff) == [
        f"check lean-challenge names the theorem {theorem}, which the trusted file {TRUSTED} "
        "does not leave to sorry; its public theorems proved by sorry are t"
    ]


@pytest.mark.parametrize("theorem", ["_root_.t", "a..b", "«t»", "t.", "\ud800"])
def test_a_theorem_name_the_driver_cannot_match_is_refused_by_the_model(
    repo: Repo, handoff: Path, theorem: str
) -> None:
    trust(handoff, HEAD + "theorem t : 1 = 1 := by\n  sorry\n")
    path = handoff / "acceptance.json"
    data = json.loads(path.read_text())
    for check in data["checks"]:
        if check["id"] == "lean-challenge":
            check["theorem"] = theorem
    path.write_text(json.dumps(data), encoding="utf-8", errors="surrogatepass")
    assert not prepare(handoff, repo.root).ready


def test_a_proof_file_whose_name_cannot_be_mounted_is_refused(repo: Repo, handoff: Path) -> None:
    path = handoff / "acceptance.json"
    data = json.loads(path.read_text())
    for check in data["checks"]:
        if "proof_file" in check:
            check["proof_file"] = 'Formal/a,b".lean'
    path.write_text(json.dumps(data))
    problems = refused(repo, handoff)
    assert any("names a proof file with a comma" in p for p in problems), problems


def test_a_check_no_task_requires_is_still_held_to_the_environments(
    repo: Repo, handoff: Path
) -> None:
    path = handoff / "acceptance.json"
    data = json.loads(path.read_text())
    unused = {**data["checks"][0], "id": "unused", "environment": "node@20"}
    path.write_text(json.dumps({**data, "checks": [*data["checks"], unused]}))
    assert any(
        "check unused names the environment node@20, which does not exist" in p
        for p in refused(repo, handoff)
    )


def test_an_environment_the_controller_cannot_start_is_refused_at_prepare(
    repo: Repo, handoff: Path
) -> None:
    path = handoff / "run.yaml"
    path.write_text(
        path.read_text().replace("environment: shell@project", "environment: node@20", 1)
    )
    assert any(
        "names the environment node@20, which does not exist" in p for p in refused(repo, handoff)
    )


def test_a_route_policy_the_worker_cannot_route_is_refused_at_prepare(
    repo: Repo, handoff: Path
) -> None:
    path = handoff / "run.yaml"
    path.write_text(
        path.read_text().replace("route_policy: standard-code@1", "route_policy: x@1", 1)
    )
    (problem,) = refused(repo, handoff)
    assert problem.endswith(
        "names the route policy x@1, which does not exist; the known ones are "
        "grounded-writing@1, small-code@1, standard-code@1, top-code@1"
    )


def test_a_proof_task_that_leaves_out_a_check_is_refused_at_prepare(
    repo: Repo, handoff: Path
) -> None:
    path = handoff / "run.yaml"
    path.write_text(path.read_text().replace(", lean-recheck]", "]"))
    assert refused(repo, handoff) == ["proof task lean-proof lacks the checks lean_recheck"]

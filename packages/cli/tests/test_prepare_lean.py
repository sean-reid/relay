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
    ],
)
def test_a_trusted_file_without_a_public_theorem_left_to_sorry_is_a_fault_of_the_handoff(
    repo: Repo, handoff: Path, text: str
) -> None:
    trust(handoff, text)
    assert refused(repo, handoff) == [
        f"the trusted file {TRUSTED} of check lean-challenge has no public theorem proved by sorry"
    ]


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


def test_a_proof_task_that_leaves_out_a_check_is_refused_at_prepare(
    repo: Repo, handoff: Path
) -> None:
    path = handoff / "run.yaml"
    path.write_text(path.read_text().replace(", lean-recheck]", "]"))
    assert refused(repo, handoff) == ["proof task lean-proof lacks the checks lean_recheck"]

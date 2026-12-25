"""`prove` over a real Lean proof task in the real Lean image: the checks run on the pinned
commit and a `sorry` fails them for its own reason."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner
from vet_lean_support import STATEMENTS, THEOREMS

from relay_cli.init import initialize
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_controller import prove_main, prove_runner
from relay_controller.environments import Sandboxes
from relay_controller.main import main as controller
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

PROOF = (
    "namespace Shapes\n\n"
    "theorem succ_pos' (n : Nat) (h : 0 < n) : 0 < n + 1 := Nat.succ_pos n\n\n"
    "end Shapes\n"
)
BROKEN = STATEMENTS["namespaced"].replace("sorry", "exact nope")


@pytest.fixture
def lean(lean_sandboxes: Sandboxes, monkeypatch: pytest.MonkeyPatch, repo: Repo) -> Sandboxes:
    lean_sandboxes.ready(["lean@4.36.0"])
    monkeypatch.setattr(prove_main, "container_sandboxes", lambda labels=None: lean_sandboxes)
    monkeypatch.setattr(prove_runner, "container_sandboxes", lambda labels=None: lean_sandboxes)
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
    return lean_sandboxes


def handoff(repo: Repo, tmp_path: Path, pinned: str) -> Path:
    """A ready handoff for the namespaced statement whose pinned commit holds `pinned`."""
    repo.write("Proofs/namespaced.lean", STATEMENTS["namespaced"])
    repo.commit("add the statement")
    spec = tmp_path / "spec" / "spec.yaml"
    spec.parent.mkdir()
    (spec.parent / "brief.md").write_text("# Goal\n\nProve the statement.\n")
    task = {
        "id": "namespaced",
        "kind": "lean_proof",
        "proof_file": "Proofs/namespaced.lean",
        "theorem": THEOREMS["namespaced"],
    }
    spec.write_text(yaml.safe_dump({"brief": "brief.md", "tasks": [task]}, sort_keys=False))
    out = tmp_path / "handoff"
    assert initialize(spec, out, repo.root).problems == []
    if pinned != STATEMENTS["namespaced"]:
        repo.write("Proofs/namespaced.lean", pinned)
        repo.commit("work on the proof")
    assert prepare(out, repo.root).ready
    return out


def proved(
    directory: Path, capsys: pytest.CaptureFixture[str], *flags: str
) -> tuple[int, dict[str, dict[str, Any]]]:
    code = controller(["prove", str(directory), "--json", *flags])
    found = json.loads(capsys.readouterr().out)
    return code, {item["id"]: item for item in found["tasks"][0]["checks"]}


def test_a_sorry_fails_the_axioms_and_the_kernel_and_holds_the_rest(
    lean: Sandboxes, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = handoff(repo, tmp_path, STATEMENTS["namespaced"])
    code, found = proved(directory, capsys)
    assert code == 0
    assert {name: item["classification"] for name, item in found.items()} == {
        "namespaced-builds": "passes",
        "namespaced-statement": "passes",
        "namespaced-axioms": "fails",
        "namespaced-kernel": "fails",
    }
    assert found["namespaced-axioms"]["reason"] == "axioms: sorryAx"
    assert found["namespaced-kernel"]["reason"] == "kernel: rejected"
    assert found["namespaced-axioms"]["strength"] == "strong"


def test_a_finished_proof_passes_every_check_and_proves_nothing(
    lean: Sandboxes, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = handoff(repo, tmp_path, PROOF)
    code, found = proved(directory, capsys)
    assert code == 1
    assert {item["classification"] for item in found.values()} == {"passes"}
    assert not any(item["ok"] for item in found.values())


def test_a_proof_that_does_not_compile_is_not_a_failure_for_the_right_reason(
    lean: Sandboxes, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = handoff(repo, tmp_path, BROKEN)
    code, found = proved(directory, capsys)
    assert code == 1
    assert found["namespaced-builds"]["classification"] == "wrong_reason"
    assert "nope" in found["namespaced-builds"]["reason"]
    assert found["namespaced-axioms"]["classification"] == "wrong_reason"


def test_the_local_runner_reads_the_structure_and_says_so(
    lean: Sandboxes, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = handoff(repo, tmp_path, STATEMENTS["namespaced"])
    code, found = proved(directory, capsys, "--runner", "local")
    assert code == 0
    assert {item["classification"] for item in found.values()} == {"not_executed"}
    assert "needs the container runner" in found["namespaced-axioms"]["reason"]
    assert found["namespaced-axioms"]["structure"] == "ok"


def test_review_shows_the_passing_lean_checks_as_guards_and_the_sorry_checks_as_strong(
    lean: Sandboxes, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = handoff(repo, tmp_path, STATEMENTS["namespaced"])
    assert controller(["prove", str(directory), "--json"]) == 0
    proof = tmp_path / "proof.json"
    proof.write_text(capsys.readouterr().out)
    cli = CliRunner()
    scoped = cli.invoke(app, ["scope", str(directory), "--proof", str(proof)])
    assert scoped.exit_code == 0, scoped.output
    assert prepare(directory, repo.root).ready
    reviewed = cli.invoke(app, ["review", str(directory), "--json"])
    assert reviewed.exit_code == 0, reviewed.output
    checks = {item["id"]: item for item in json.loads(reviewed.output)["tasks"][0]["checks"]}
    assert {name: (item["strength"], item["guard"]) for name, item in checks.items()} == {
        "namespaced-builds": ("guard", True),
        "namespaced-statement": ("guard", True),
        "namespaced-axioms": ("strong", False),
        "namespaced-kernel": ("strong", False),
    }

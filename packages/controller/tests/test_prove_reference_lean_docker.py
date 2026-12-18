"""`prove --reference` over a real Lean proof task in the real Lean image: the build, challenge,
axioms and kernel checks pass a real proof and refuse a `sorry`."""

import json
from pathlib import Path

import pytest
import yaml
from vet_lean_support import STATEMENTS, THEOREMS

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_controller import prove_main
from relay_controller.environments import Sandboxes
from relay_controller.main import main as controller
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

PROOF = (
    "namespace Shapes\n\n"
    "theorem succ_pos' (n : Nat) (h : 0 < n) : 0 < n + 1 := Nat.succ_pos n\n\n"
    "end Shapes\n"
)


def test_a_real_proof_passes_every_lean_check_and_a_sorry_does_not(
    repo: Repo,
    tmp_path: Path,
    lean_sandboxes: Sandboxes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lean_sandboxes.ready(["lean@4.36.0"])
    monkeypatch.setattr(prove_main, "container_sandboxes", lambda labels=None: lean_sandboxes)
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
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
    assert prepare(out, repo.root).ready
    root = tmp_path / "reference"
    (root / "Proofs").mkdir(parents=True)
    (root / "Proofs/namespaced.lean").write_text(PROOF)
    assert controller(["prove", str(out), "--reference", str(root), "--runs", "2", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["proven"] is True
    assert found["checks"]
    assert all(item["passes"] == 2 for item in found["checks"])
    (root / "Proofs/namespaced.lean").write_text(STATEMENTS["namespaced"])
    assert controller(["prove", str(out), "--reference", str(root), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["proven"] is False

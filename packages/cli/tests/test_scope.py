"""agentctl scope fed the real output of relay-controller prove, in the order an owner runs them."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.main import main as controller
from relay_domain.bundle import INDEX_FILE
from relay_domain.proof import SCOPING_FILE, SCOPING_MAX_BYTES, ScopingRecord
from repo_fixture import Repo

runner = CliRunner()
SPEC = {
    "brief": "brief.md",
    "tasks": [
        {
            "id": "api",
            "kind": "code",
            "goal": "Add the second reach.",
            "writable_paths": ["src/**"],
            "checks": ["has-reach", "still-builds"],
            "tier": "standard",
            "budget_usd": "2.50",
        },
        {
            "id": "docs",
            "kind": "documentation",
            "goal": "Write the guide.",
            "writable_paths": ["docs/**"],
            "checks": ["has-guide"],
        },
    ],
    "checks": [
        {
            "id": "has-reach",
            "argv": ["grep", "-q", "reach-two", "src/lib.rs"],
            "timeout_seconds": 30,
            "protected_paths": ["tests/**"],
        },
        {
            "id": "still-builds",
            "argv": ["test", "-s", "README.md"],
            "timeout_seconds": 30,
            "regression_guard": True,
        },
        {"id": "has-guide", "argv": ["test", "-s", "docs/guide.md"], "timeout_seconds": 30},
    ],
}


def agentctl(*arguments: str) -> tuple[int, str]:
    done = runner.invoke(app, list(arguments))
    return done.exit_code, done.output


def prove(directory: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = controller(["prove", str(directory), "--json"])
    return code, capsys.readouterr().out


@pytest.fixture
def made(repo: Repo, tmp_path: Path) -> tuple[Path, Path]:
    """A prepared handoff over `repo` and the file holding what prove printed for it."""
    repo.git("remote", "add", "origin", "git@github.com:acme/project.git")
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec" / "brief.md").write_text("# Goal\n\nShip it.\n")
    spec = tmp_path / "spec" / "spec.yaml"
    spec.write_text(yaml.safe_dump(SPEC, sort_keys=False))
    out = tmp_path / "handoff"
    assert agentctl("init", str(spec), "--out", str(out), "--repo", str(repo.root))[0] == 0
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    return out, tmp_path / "proof.json"


def scope(directory: Path, proof: Path, *flags: str) -> tuple[int, str]:
    return agentctl("scope", str(directory), "--proof", str(proof), *flags)


def test_the_whole_order_init_prepare_prove_scope_prepare_prove(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    code, printed = prove(out, capsys)
    proof.write_text(printed)
    assert code == 0
    document = json.loads(printed)
    assert document["schema_version"] == "2.0"
    assert {t["id"]: t["strength"] for t in document["tasks"]} == {
        "api": "adequate",
        "docs": "weak",
    }

    done, output = scope(out, proof, "--chosen-by", "owner", "--chosen-by", "docs=advice")
    assert done == 0, output
    assert f"agentctl prepare {out}" in output
    assert (out / SCOPING_FILE).is_file()

    assert controller(["prove", str(out)]) == 2
    assert "attachments/scoping.json is not in bundle.json" in capsys.readouterr().err

    done, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert done == 0, output
    listed = {entry["path"] for entry in json.loads((out / INDEX_FILE).read_text())["files"]}
    assert SCOPING_FILE in listed

    code, again = prove(out, capsys)
    assert code == 0
    after = json.loads(again)
    acceptance = hashlib.sha256((out / "acceptance.json").read_bytes()).hexdigest()
    record = ScopingRecord.model_validate_json((out / SCOPING_FILE).read_text())
    assert record.acceptance_sha256 == after["acceptance_sha256"] == acceptance
    assert record.manifest_sha256 == after["manifest_sha256"] == document["manifest_sha256"]
    assert record.commit == after["commit"] == repo.git("rev-parse", "HEAD")


def test_the_record_holds_the_scoping_and_nothing_of_the_checks(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    assert scope(out, proof, "--chosen-by", "owner", "--chosen-by", "docs=advice")[0] == 0
    text = (out / SCOPING_FILE).read_text()
    record: dict[str, Any] = json.loads(text)
    assert len(text.encode()) < SCOPING_MAX_BYTES
    api, docs = record["tasks"]
    assert (api["id"], api["kind"], api["tier"], api["route_policy"]) == (
        "api",
        "code",
        "standard",
        "standard-code@1",
    )
    assert (api["model_budget_usd"], api["chosen_by"], api["strength"]) == (
        "2.50",
        "owner",
        "adequate",
    )
    assert (docs["kind"], docs["tier"], docs["chosen_by"]) == ("documentation", None, "advice")
    guard = next(c for c in api["checks"] if c["id"] == "still-builds")
    assert guard == {
        "id": "still-builds",
        "kind": "command",
        "classification": "passes",
        "strength": "guard",
        "guard": True,
        "exit_status": 0,
        "caution": None,
    }
    for leaked in ("reach-two", "grep", "README", "docs/guide.md", "seconds", 'reason":'):
        assert leaked not in text.replace("strength_reason", "")


def test_a_second_run_replaces_the_record_and_leaves_no_temporary_file(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    assert scope(out, proof)[0] == 0
    first = json.loads((out / SCOPING_FILE).read_text())
    assert {t["chosen_by"] for t in first["tasks"]} == {"default"}
    assert scope(out, proof, "--chosen-by", "advice")[0] == 0
    second = json.loads((out / SCOPING_FILE).read_text())
    assert {t["chosen_by"] for t in second["tasks"]} == {"advice"}
    assert not [p for p in out.iterdir() if p.name.startswith(".scoping")]


def test_a_proof_of_another_acceptance_file_is_refused(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    path = out / "acceptance.json"
    path.write_text(path.read_text() + "\n")
    code, output = scope(out, proof)
    assert code == 1
    assert "acceptance.json sha256" in output
    assert not (out / SCOPING_FILE).exists()


def test_a_proof_of_another_commit_is_refused(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    document = json.loads(prove(out, capsys)[1])
    document["commit"] = "0" * 40
    proof.write_text(json.dumps(document))
    code, output = scope(out, proof)
    assert code == 1
    assert "the proof is for commit" in output


@pytest.mark.parametrize(
    "content", ["not json", "{}", '{"schema_version": "1.0"}', '{"schema_version": "2.0"}']
)
def test_a_file_that_is_not_a_proof_is_refused(made: tuple[Path, Path], content: str) -> None:
    out, proof = made
    proof.write_text(content)
    code, output = scope(out, proof)
    assert code == 1
    assert "problem: " in output
    assert not (out / SCOPING_FILE).exists()


@pytest.mark.parametrize(
    "flags",
    [
        ("--chosen-by", "me"),
        ("--chosen-by", "ghost=owner"),
        ("--chosen-by", "owner", "--chosen-by", "advice"),
    ],
)
def test_a_bad_choice_is_refused(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    code, _ = scope(out, proof, *flags)
    assert code == 1
    assert not (out / SCOPING_FILE).exists()


def test_a_missing_proof_file_is_refused(made: tuple[Path, Path]) -> None:
    out, proof = made
    code, output = scope(out, proof)
    assert code == 1
    assert "problem: " in output

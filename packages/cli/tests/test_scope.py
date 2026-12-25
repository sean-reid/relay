"""agentctl scope fed the real output of relay-controller prove, in the order an owner runs them."""

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.main import main as controller
from relay_domain.bundle import INDEX_FILE
from relay_domain.proof import SCOPING_FILE, SCOPING_MAX_BYTES, ScopedCheck, ScopingRecord
from repo_fixture import Repo

runner = CliRunner()
SPEC: dict[str, Any] = {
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
            "argv": ["sh", "tests/check.sh"],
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
    code = controller(["prove", str(directory), "--runner", "local", "--json"])
    return code, capsys.readouterr().out


def build(repo: Repo, tmp_path: Path, plan: dict[str, Any]) -> tuple[Path, Path]:
    """A prepared handoff over `repo` and the file holding what prove printed for it."""
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    repo.write("tests/check.sh", "exit 1\n")
    repo.commit("add the check")
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec" / "brief.md").write_text("# Goal\n\nShip it.\n")
    spec = tmp_path / "spec" / "spec.yaml"
    spec.write_text(yaml.safe_dump(plan, sort_keys=False))
    out = tmp_path / "handoff"
    assert agentctl("init", str(spec), "--out", str(out), "--repo", str(repo.root))[0] == 0
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    return out, tmp_path / "proof.json"


@pytest.fixture
def made(repo: Repo, tmp_path: Path) -> tuple[Path, Path]:
    return build(repo, tmp_path, SPEC)


@pytest.fixture
def unproven(repo: Repo, tmp_path: Path) -> tuple[Path, Path]:
    checks = [dict(c) for c in SPEC["checks"]]
    checks[2] = {"id": "has-guide", "argv": ["test", "-s", "README.md"], "timeout_seconds": 30}
    return build(repo, tmp_path, SPEC | {"checks": checks})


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
    assert document["schema_version"] == "3.0"
    assert {t["id"]: t["strength"] for t in document["tasks"]} == {
        "api": "adequate",
        "docs": "weak",
    }

    done, output = scope(out, proof, "--chosen-by", "owner", "--chosen-by", "docs=advice")
    assert done == 0, output
    assert f"agentctl prepare {out}" in output
    assert (out / SCOPING_FILE).is_file()

    assert controller(["prove", str(out), "--runner", "local"]) == 2
    assert "attachments/authoring.json changed since prepare" in capsys.readouterr().err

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


def test_the_runner_of_the_proof_stays_out_of_the_uploaded_record(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    printed = prove(out, capsys)[1]
    assert json.loads(printed)["runner"] == "local"
    proof.write_text(printed)
    assert scope(out, proof)[0] == 0
    assert "runner" not in (out / SCOPING_FILE).read_text()


def test_a_proof_stored_without_a_runner_still_scopes(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    stored = json.loads(prove(out, capsys)[1])
    del stored["runner"]
    proof.write_text(json.dumps(stored))
    assert scope(out, proof)[0] == 0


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
    for leaked in ("check.sh", "README", "docs/guide.md", "seconds", 'reason":'):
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


def test_two_choices_for_one_task_are_refused_and_not_merged(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    code, output = scope(out, proof, "--chosen-by", "api=owner", "--chosen-by", "api=advice")
    assert code == 1
    assert "the task api more than once" in output
    assert not (out / SCOPING_FILE).exists()


def test_a_proof_that_did_not_prove_the_handoff_needs_the_flag(
    unproven: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = unproven
    code, printed = prove(out, capsys)
    proof.write_text(printed)
    assert code == 1
    refused, output = scope(out, proof)
    assert refused == 1
    assert "tasks docs" in output
    assert not (out / SCOPING_FILE).exists()
    allowed = runner.invoke(app, ["scope", str(out), "--proof", str(proof), "--allow-unproven"])
    assert allowed.exit_code == 0, allowed.output
    assert "warning: recording a handoff that is not proven; unproven tasks: docs" in allowed.output
    assert json.loads((out / SCOPING_FILE).read_text())["proven"] is False


def test_a_proof_larger_than_the_limit_is_refused(made: tuple[Path, Path]) -> None:
    out, proof = made
    proof.write_bytes(b" " * ((4 << 20) + 1))
    code, output = scope(out, proof)
    assert code == 1
    assert "larger than 4 MiB" in output


def test_a_pipe_in_place_of_the_proof_is_refused_without_blocking(
    made: tuple[Path, Path],
) -> None:
    out, proof = made
    os.mkfifo(proof)
    code, output = scope(out, proof)
    assert code == 1
    assert "not a regular file" in output


def test_a_symlinked_attachments_directory_is_refused(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.rmtree(out / "attachments")
    (out / "attachments").symlink_to(elsewhere)
    code, output = scope(out, proof)
    assert code == 2
    assert "symlink" in output
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("name", ["acceptance.json", "run.yaml"])
def test_a_symlinked_manifest_file_is_refused(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str], tmp_path: Path, name: str
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    moved = tmp_path / f"moved-{name}"
    (out / name).rename(moved)
    (out / name).symlink_to(moved)
    code, output = scope(out, proof)
    assert code in (1, 2)
    assert "symlink" in output
    assert not (out / SCOPING_FILE).exists()


def _edited(proof: Path, change: Any) -> None:
    document = json.loads(proof.read_text())
    change(document)
    proof.write_text(json.dumps(document))


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda d: d["tasks"].append(d["tasks"][0]), "lists a task twice"),
        (lambda d: d["tasks"][0]["checks"].append(d["tasks"][0]["checks"][0]), "lists a check"),
        (
            lambda d: d["tasks"][0]["checks"][0].update(strength="strong", classification="passes"),
            "is not strong",
        ),
        (lambda d: d["tasks"][0]["checks"][0].update(caution="x" * 301), "300"),
        (lambda d: d["tasks"][0]["checks"][0].update(kind="free text"), "kind"),
        (lambda d: d.update(proven=False), "proven does not agree"),
        (lambda d: d["tasks"][0].update(strength="strong"), "weakest proving"),
        (lambda d: d.update(held_out_sha256={"has-reach": "0" * 64}), "held-out files"),
        (lambda d: d["tasks"].pop(), "does not cover"),
    ],
)
def test_a_hand_edited_proof_is_refused(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str], change: Any, named: str
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    _edited(proof, change)
    code, output = scope(out, proof)
    assert code == 1
    assert named in output
    assert not (out / SCOPING_FILE).exists()


def test_prepare_refuses_a_record_after_the_acceptance_file_changes(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    assert scope(out, proof)[0] == 0
    path = out / "acceptance.json"
    path.write_text(path.read_text() + "\n")
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 1
    assert "attachments/scoping.json describes acceptance.json sha256" in output
    assert "run relay-controller prove and agentctl scope again" in output


def test_prepare_refuses_a_record_after_the_commit_moves(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    assert scope(out, proof)[0] == 0
    repo.write("src/more.txt", "more\n")
    repo.commit("move on")
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 1
    assert "describes commit" in output


def test_prepare_refuses_a_record_that_is_not_one(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    assert scope(out, proof)[0] == 0
    (out / SCOPING_FILE).write_text("{}")
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 1
    assert "attachments/scoping.json:" in output


def test_a_caution_on_a_passing_guard_reaches_the_record_and_the_review_screen(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    document = json.loads(prove(out, capsys)[1])
    said = "its test report is incomplete, go test reported ok for 3 packages and shows PASS 2"
    guard = next(
        item
        for task in document["tasks"]
        for item in task["checks"]
        if item["id"] == "still-builds"
    )
    guard["caution"] = said
    proof.write_text(json.dumps(document))
    code, output = scope(out, proof)
    assert code == 1
    assert "needs schema 3.1" in output
    document["schema_version"] = "3.1"
    proof.write_text(json.dumps(document))
    assert scope(out, proof)[0] == 0
    record = json.loads((out / SCOPING_FILE).read_text())
    assert record["schema_version"] == "1.1"
    kept = next(c for t in record["tasks"] for c in t["checks"] if c["id"] == "still-builds")
    assert kept["caution"] == said
    assert agentctl("prepare", str(out), "--repo", str(repo.root))[0] == 0
    code, screen = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 0, screen
    assert f"caution: {said}" in " ".join(screen.split())


def test_rejects_reach_the_record_and_the_review_screen(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    document = json.loads(prove(out, capsys)[1])
    reach = next(
        item for task in document["tasks"] for item in task["checks"] if item["id"] == "has-reach"
    )
    reach["rejects"] = {"rejected": 9, "total": 9, "accepted": []}
    proof.write_text(json.dumps(document))
    assert "need schema 3.2" in scope(out, proof)[1]
    document["schema_version"] = "3.2"
    proof.write_text(json.dumps(document))
    assert scope(out, proof)[0] == 0
    record = json.loads((out / SCOPING_FILE).read_text())
    assert record["schema_version"] == "1.2"
    kept = next(c for t in record["tasks"] for c in t["checks"] if c["id"] == "has-reach")
    assert kept["rejects"] == {
        "rejected": 9,
        "errored": 0,
        "not_run": 0,
        "total": 9,
        "accepted": [],
    }
    assert agentctl("prepare", str(out), "--repo", str(repo.root))[0] == 0
    code, screen = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 0, screen
    assert "rejects 9/9" in screen


def test_a_fakes_note_reaches_the_record_and_the_review_screen(
    repo: Repo, made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    document = json.loads(prove(out, capsys)[1])
    said = (
        "fakes skipped: no file the task may write, other than tests, exists at the pinned commit"
    )
    document["tasks"][0]["fakes"] = said
    document["schema_version"] = "3.2"
    proof.write_text(json.dumps(document))
    assert scope(out, proof)[0] == 0
    record = json.loads((out / SCOPING_FILE).read_text())
    assert record["schema_version"] == "1.2"
    assert record["tasks"][0]["fakes"] == said
    assert "fakes" not in record["tasks"][1]
    assert agentctl("prepare", str(out), "--repo", str(repo.root))[0] == 0
    code, screen = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 0, screen
    assert said in " ".join(screen.split())


def test_a_check_that_did_not_fail_as_a_check_may_carry_a_caution() -> None:
    fields: dict[str, Any] = {
        "id": "unit",
        "kind": "command",
        "classification": "wrong_reason",
        "strength": "unproven",
        "guard": False,
        "exit_status": 0,
        "caution": "its test report is incomplete",
    }
    assert ScopedCheck.model_validate(fields).caution == fields["caution"]
    with pytest.raises(ValueError, match="strong"):
        ScopedCheck.model_validate(
            fields | {"classification": "fails", "strength": "strong", "exit_status": 1}
        )


def test_a_record_without_a_caution_keeps_the_older_schema(
    made: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    out, proof = made
    proof.write_text(prove(out, capsys)[1])
    assert json.loads(proof.read_text())["schema_version"] == "3.0"
    assert scope(out, proof)[0] == 0
    assert json.loads((out / SCOPING_FILE).read_text())["schema_version"] == "1.0"

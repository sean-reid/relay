"""The authoring record through a real init, prepare, prove, scope, prepare, review and submit."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_scope import SPEC, agentctl, prove, scope

from relay_domain.authoring import AUTHORING_FILE, AuthoringRecord
from relay_domain.bundle import INDEX_FILE
from relay_store.backend import file_backend
from repo_fixture import Repo

HIDDEN = {
    "id": "hidden",
    "argv": ["sh", "checks/hidden.sh"],
    "timeout_seconds": 30,
    "held_out": "hidden",
}
HELD_SCRIPT = "echo case-1: expected 2\nexit 1\n"


def plan() -> dict[str, Any]:
    tasks = [dict(task) for task in SPEC["tasks"]]
    tasks[0]["checks"] = [*tasks[0]["checks"], "hidden"]
    return SPEC | {"tasks": tasks, "checks": [*SPEC["checks"], HIDDEN]}


def initialize(repo: Repo, tmp_path: Path, *flags: str) -> Path:
    repo.git("remote", "set-url", "origin", "git@github.com:octo-org/example.git")
    repo.write("tests/check.sh", "echo one\nexit 1\n")
    repo.commit("add the check")
    (tmp_path / "spec" / "hidden" / "checks").mkdir(parents=True)
    (tmp_path / "spec" / "hidden" / "checks" / "hidden.sh").write_text(HELD_SCRIPT)
    (tmp_path / "spec" / "brief.md").write_text("# Goal\n\nShip it.\n")
    spec = tmp_path / "spec" / "spec.yaml"
    spec.write_text(yaml.safe_dump(plan(), sort_keys=False))
    out = tmp_path / "handoff"
    code, output = agentctl("init", str(spec), "--out", str(out), "--repo", str(repo.root), *flags)
    assert code == 0, output
    return out


def prepare(repo: Repo, out: Path) -> None:
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output


def record(out: Path) -> AuthoringRecord:
    return AuthoringRecord.model_validate_json((out / AUTHORING_FILE).read_text())


def bundle(out: Path) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((out / INDEX_FILE).read_text())
    return found


def test_init_prove_scope_prepare_and_review_carry_the_record(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = initialize(repo, tmp_path)
    first = record(out)
    assert (first.checks, first.held_out_checks, first.inits, first.prove_rounds) == (4, 1, 1, 0)
    assert (first.check_lines, first.held_out_lines) == (2, 2)
    prepare(repo, out)
    proof = tmp_path / "proof.json"
    code, printed = prove(out, capsys)
    proof.write_text(printed)
    assert code == 0
    assert scope(out, proof)[0] == 0
    assert scope(out, proof)[0] == 0
    scoped = record(out)
    assert scoped.prove_rounds == 1
    assert scoped.first_init_at == first.first_init_at
    prepare(repo, out)
    assert AUTHORING_FILE in {entry["path"] for entry in bundle(out)["files"]}

    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    line = " ".join(screen.split("authoring:")[1].split("REQUIREMENTS")[0].split())
    assert line.startswith("4 checks (1 held out), 4 lines, 1 prove round, at most ")
    assert line.endswith("min since the first init")
    shown = json.loads(agentctl("review", str(out), "--json")[1])["authoring"]
    assert (shown["checks"], shown["lines"], shown["inits"]) == (4, 4, 1)


def test_a_second_prepare_changes_nothing(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    before = (bundle(out), (out / AUTHORING_FILE).read_bytes())
    prepare(repo, out)
    assert (bundle(out), (out / AUTHORING_FILE).read_bytes()) == before


def test_a_second_init_keeps_the_first_time_and_the_rounds(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    proof = tmp_path / "proof.json"
    proof.write_text(prove(out, capsys)[1])
    assert scope(out, proof)[0] == 0
    first = record(out)
    spec = tmp_path / "spec" / "spec.yaml"
    code, output = agentctl(
        "init", str(spec), "--out", str(out), "--repo", str(repo.root), "--force"
    )
    assert code == 0, output
    again = record(out)
    assert (again.inits, again.prove_rounds) == (2, 1)
    assert again.first_init_at == first.first_init_at


def test_a_handoff_without_the_record_reviews_and_submits(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    (out / AUTHORING_FILE).unlink()
    prepare(repo, out)
    assert AUTHORING_FILE not in {entry["path"] for entry in bundle(out)["files"]}
    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    assert "authoring:" not in screen
    assert json.loads(agentctl("review", str(out), "--json")[1])["authoring"] is None
    store = tmp_path / "store"
    code, output = agentctl("submit", str(out), "--store", str(store))
    assert code == 0, output


def test_a_handoff_with_the_record_submits_and_the_run_keeps_it(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    store = tmp_path / "store"
    code, output = agentctl("submit", str(out), "--store", str(store))
    assert code == 0, output
    backend = file_backend(store)
    run = backend.records.runs(10, None).runs[0]
    stored = backend.inputs.input_file(run.input_revision, AUTHORING_FILE).read_bytes()
    assert stored == (out / AUTHORING_FILE).read_bytes()


def test_a_damaged_record_is_left_out_of_the_screen(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    (out / AUTHORING_FILE).write_text("{not json")
    prepare(repo, out)
    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    assert "authoring:" not in screen

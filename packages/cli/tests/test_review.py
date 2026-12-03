"""agentctl review on real prepared handoffs, through the typer app, with the real prove."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.review import build
from relay_cli.review_text import WIDTH, render
from relay_controller.main import main as controller
from relay_domain.bundle import INDEX_FILE, BundleFile, content_hash
from repo_fixture import Repo

runner = CliRunner()
FIXTURES = Path(__file__).parents[3] / "fixtures" / "handoffs"
SECTIONS = [
    "WHAT AND WHERE",
    "PROOF",
    "TASKS",
    "MONEY",
    "PUBLICATION",
    "OPEN QUESTIONS",
    "ADVICE",
    "YOU ARE AGREEING TO",
]


def agentctl(*arguments: str) -> tuple[int, str]:
    done = runner.invoke(app, list(arguments))
    return done.exit_code, done.output


def tree_digest(directory: Path) -> dict[str, str]:
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def slice_repo(repo: Repo) -> Repo:
    repo.write("src/api.txt", "nothing yet\n")
    repo.commit("add the notes")
    return repo


def make(repo: Repo, tmp_path: Path, fixture: str = "local-slice") -> Path:
    out = tmp_path / "handoff"
    shutil.copytree(FIXTURES / fixture, out)
    (out / "script.json").unlink(missing_ok=True)
    (out / "brief.md").write_text("# Goal\n\nDescribe reach in three places.\n")
    (out / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
    decision = {"id": "wording", "summary": "Call it reach.", "status": "decided"}
    (out / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    return out


def prepare(repo: Repo, out: Path) -> None:
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output


@pytest.fixture
def prepared(repo: Repo, tmp_path: Path) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    return out


def proved(repo: Repo, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert controller(["prove", str(out), "--json"]) in (0, 1)
    proof = tmp_path / "proof.json"
    proof.write_text(capsys.readouterr().out)
    code, output = agentctl("scope", str(out), "--proof", str(proof), "--allow-unproven")
    assert code == 0, output
    prepare(repo, out)


def fits(output: str, directory: Path) -> bool:
    """No line is past the width, except one that holds the directory's path, which is not cut."""
    return all(len(line) <= WIDTH or str(directory) in line for line in output.splitlines())


def headings(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.isupper()]


def test_a_prepared_handoff_prints_every_section_in_order(prepared: Path, repo: Repo) -> None:
    before = tree_digest(prepared)
    code, output = agentctl("review", str(prepared), "--repo", str(repo.root))
    assert code == 0, output
    assert output.startswith("REVIEW  ")
    assert headings(output) == SECTIONS
    assert [line for line in output.splitlines() if line.startswith("task ")] == [
        "task api  code",
        "task cli  code",
        "task guide  documentation",
    ]
    assert "up to 60 turns" in output
    assert "check api-has-reach  command  not proven" in output
    assert "has not been proved" in output
    assert f"agentctl submit {prepared}" in output
    assert "3 weak or unproven tasks" in output
    assert "gross ceiling $6.00, not over the $25 approval line" in output
    assert "if this repository is on the advice list" in output.lower()
    assert fits(output, prepared)
    assert "\x1b" not in output
    assert tree_digest(prepared) == before


def test_a_proved_handoff_shows_strengths(
    prepared: Path, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proved(repo, prepared, tmp_path, capsys)
    before = tree_digest(prepared)
    code, output = agentctl("review", str(prepared))
    assert code == 0, output
    assert "has not been proved" not in output
    assert "check api-has-reach  command  fails, " in output
    assert "not proven" not in output
    assert "  strength: weak, " in output
    document = json.loads(agentctl("review", str(prepared), "--json")[1])
    assert document["proof"]["state"] == "current"
    assert all(task["strength"] for task in document["tasks"])
    assert fits(output, prepared)
    assert tree_digest(prepared) == before


def test_a_directory_edited_after_prepare_is_stale(prepared: Path, repo: Repo) -> None:
    with (prepared / "acceptance.json").open("a") as handle:
        handle.write("\n")
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert "acceptance.json changed since prepare" in output
    assert "task " not in output
    assert "YOU ARE AGREEING TO" not in output


def test_a_file_the_index_does_not_list_is_stale(prepared: Path) -> None:
    (prepared / "extra.txt").write_text("x")
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert "extra.txt was added after the bundle was prepared" in output


def test_a_moved_repository_head_is_stale(prepared: Path, repo: Repo) -> None:
    repo.write("src/more.txt", "x\n")
    repo.commit("move head")
    code, output = agentctl("review", str(prepared), "--repo", str(repo.root))
    assert code == 2
    assert "the bundle was prepared" in " ".join(output.split())
    assert agentctl("review", str(prepared))[0] == 0


def test_an_unprepared_directory_is_refused(repo: Repo, tmp_path: Path) -> None:
    out = make(repo, tmp_path)
    code, output = agentctl("review", str(out))
    assert code == 2
    assert f"{INDEX_FILE} is missing" in output
    assert "task " not in output


def test_a_refused_prepare_shows_what_it_reported(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    decision = {"id": "shape", "summary": "Pick an API shape.", "status": "open"}
    (out / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    assert agentctl("prepare", str(out), "--repo", str(repo.root))[0] == 1
    code, output = agentctl("review", str(out))
    assert code == 2
    assert "prepare reported: decision shape is still open: Pick an API shape." in output


def reindex(out: Path) -> None:
    """The index over what the directory holds now, as prepare would write it were it willing."""
    index = json.loads((out / INDEX_FILE).read_text())
    files = tuple(
        BundleFile(
            path=entry["path"],
            sha256=hashlib.sha256((out / entry["path"]).read_bytes()).hexdigest(),
            size=(out / entry["path"]).stat().st_size,
        )
        for entry in index["files"]
    )
    index["files"] = [file.model_dump() for file in files]
    index["content_sha256"] = content_hash(files)
    (out / INDEX_FILE).write_text(json.dumps(index))


def test_an_open_decision_in_a_current_bundle_blocks(prepared: Path) -> None:
    decision = {"id": "shape", "summary": "Pick an API shape.", "status": "open"}
    (prepared / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    reindex(prepared)
    code, output = agentctl("review", str(prepared))
    assert code == 1, output
    assert "blocks submit: decision shape is still open: Pick an API shape." in output
    assert "YOU ARE AGREEING TO" in output


def test_a_warning_is_printed_word_for_word_and_does_not_change_the_status(
    repo: Repo, tmp_path: Path
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    path = out / "run.yaml"
    path.write_text(path.read_text().replace("max_parallel_tasks: 1", "max_parallel_tasks: 2"))
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0
    assert "warning: execution.max_parallel_tasks is 2, but tasks run one at a time" in output


def test_a_record_for_another_handoff_is_ignored_with_its_reason(
    prepared: Path, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proved(repo, prepared, tmp_path, capsys)
    path = prepared / "run.yaml"
    path.write_text(path.read_text().replace("Add the reach function", "Add the reach call"))
    reindex(prepared)
    code, output = agentctl("review", str(prepared))
    assert code == 0, output
    assert "describes manifest hash" in output
    assert "check api-has-reach  command  not proven" in output
    proof = json.loads(agentctl("review", "--json", str(prepared))[1])["proof"]
    assert proof["state"] == "other_handoff"


def test_json_and_text_come_from_one_structure(prepared: Path, repo: Repo) -> None:
    code, printed = agentctl("review", str(prepared), "--json")
    document = json.loads(printed)
    assert code == document["exit_code"] == 0
    assert document == json.loads(json.dumps(build(prepared)))
    assert render(document) == agentctl("review", str(prepared))[1]
    assert set(document) >= {
        "schema_version",
        "where",
        "proof",
        "tasks",
        "money",
        "publication",
        "open",
        "advice",
        "agreeing",
    }
    assert document["money"]["gross_ceiling_usd"] == "6.00"


def test_control_characters_in_a_goal_are_removed(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    path = out / "run.yaml"
    path.write_text(
        path.read_text().replace("Add the reach function", "Add \\x1b[2Jthe\\x07 reach")
    )
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0
    assert "\x1b" not in output
    assert "\x07" not in output
    assert "goal: Add [2Jthe reach" in output


def test_a_long_goal_is_wrapped_and_never_cut(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    goal = " ".join(f"word{number}" for number in range(80))
    path = out / "run.yaml"
    path.write_text(path.read_text().replace("Add the reach function to the API notes.", goal))
    prepare(repo, out)
    output = agentctl("review", str(out))[1]
    assert fits(output, out)
    assert " ".join(output.split()).count(goal) == 1


def test_a_lean_handoff_lists_its_derived_checks_as_unproven(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.write(
        "Proofs/EvenAdd.lean",
        (FIXTURES / "lean-proof/heldout/lean/trusted/EvenAdd.lean").read_text(),
    )
    repo.commit("add the statement")
    out = make(repo, tmp_path, "lean-proof")
    prepare(repo, out)
    proved(repo, out, tmp_path, capsys)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    for check in ("proof-builds", "proof-statement", "proof-axioms", "proof-kernel"):
        assert f"check {check}  lean_" in output
    assert "unproven" in output

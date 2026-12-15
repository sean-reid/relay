"""agentctl review on real prepared handoffs, through the typer app, with the real prove."""

import hashlib
import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from relay_cli import bundle_read
from relay_cli.main import app
from relay_cli.review import build
from relay_cli.review_text import WIDTH, render
from relay_controller.main import main as controller
from relay_domain.bundle import INDEX_FILE, BundleFile, content_hash
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from repo_fixture import Repo

runner = CliRunner()
FIXTURES = Path(__file__).parents[3] / "fixtures" / "handoffs"
SECTIONS = [
    "PULL REQUEST",
    "WHAT AND WHERE",
    "PROOF",
    "REQUIREMENTS",
    "TASKS",
    "MONEY",
    "PUBLICATION",
    "WARNINGS",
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
    assert controller(["prove", str(out), "--runner", "local", "--json"]) in (0, 1)
    proof = tmp_path / "proof.json"
    proof.write_text(capsys.readouterr().out)
    code, output = agentctl("scope", str(out), "--proof", str(proof), "--allow-unproven")
    assert code == 0, output
    prepare(repo, out)


def is_path_line(line: str) -> bool:
    """A line that is only an absolute path, which is never cut."""
    return len(line.split()) == 1 and line.strip().startswith("/")


def fits(output: str, directory: Path) -> bool:
    """No line is past the width, except one that holds a path, which is not cut."""
    return all(
        len(line) <= WIDTH or str(directory) in line or is_path_line(line)
        for line in output.splitlines()
    )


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
    assert "OPEN DECISIONS" in output
    assert "decision shape: Pick an API shape." in output
    assert "prepare reported: decision shape is still open: Pick an API shape." in output


def reindex(out: Path) -> None:
    """The index over what the directory holds now, and the preflight that names it, as prepare would write them were it willing."""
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
    index["manifest_sha256"] = manifest_hash(
        RunManifest.model_validate(load_yaml((out / "run.yaml").read_text()))
    )
    (out / INDEX_FILE).write_text(json.dumps(index))
    report = json.loads((out / "preflight.json").read_text())
    report["bundle"]["content_sha256"] = index["content_sha256"]
    (out / "preflight.json").write_text(json.dumps(report))


def test_an_open_decision_in_a_bundle_indexed_by_hand_exits_one(prepared: Path) -> None:
    """prepare never leaves an index beside an open decision; only a re-indexed edit gets here."""
    decision = {"id": "shape", "summary": "Pick an API shape.", "status": "open"}
    (prepared / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    reindex(prepared)
    code, output = agentctl("review", str(prepared))
    assert code == 1, output
    assert "decision shape: Pick an API shape." in output
    assert "each one blocks submit" in output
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
    assert "  execution.max_parallel_tasks is 2, but tasks run one at a time" in output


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
    destination = json.loads(printed)["where"]["destination"]
    assert document == json.loads(json.dumps(build(prepared, None, destination)))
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


def edit_run(out: Path, old: str, new: str) -> None:
    path = out / "run.yaml"
    assert old in path.read_text()
    path.write_text(path.read_text().replace(old, new))


def test_a_manifest_that_does_not_have_the_indexed_hash_is_refused(prepared: Path) -> None:
    edit_run(prepared, "Add the reach function", "Add the reach call")
    index = json.loads((prepared / INDEX_FILE).read_text())
    files = tuple(
        BundleFile(
            path=e["path"],
            sha256=hashlib.sha256((prepared / e["path"]).read_bytes()).hexdigest(),
            size=(prepared / e["path"]).stat().st_size,
        )
        for e in index["files"]
    )
    index["files"] = [file.model_dump() for file in files]
    index["content_sha256"] = content_hash(files)
    (prepared / INDEX_FILE).write_text(json.dumps(index))
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert "does not have the manifest hash the index records" in " ".join(output.split())
    assert "task " not in output


@pytest.mark.parametrize("bad", ["/etc/hosts", "../outside.txt"])
def test_an_index_path_outside_the_handoff_is_refused(prepared: Path, bad: str) -> None:
    index = json.loads((prepared / INDEX_FILE).read_text())
    index["files"][0]["path"] = bad
    (prepared / INDEX_FILE).write_text(json.dumps(index))
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert "task " not in output


def test_a_symlinked_parent_of_a_listed_file_is_refused(
    prepared: Path, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proved(repo, prepared, tmp_path, capsys)
    moved = tmp_path / "moved"
    (prepared / "attachments").rename(moved)
    (prepared / "attachments").symlink_to(moved)
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert "goes through a symlink" in output
    assert "task " not in output


def test_each_listed_file_is_read_once_and_shown_from_those_bytes(
    prepared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []
    real = bundle_read.read_once

    def swapping(path: Path) -> tuple[str, int, bytes | None]:
        found = real(path)
        reads.append(path.name)
        if path.name == "acceptance.json":
            path.write_text("swapped after it was read")
        return found

    monkeypatch.setattr(bundle_read, "read_once", swapping)
    code, output = agentctl("review", str(prepared))
    assert code == 0, output
    assert "check api-has-reach  command" in output
    assert len(reads) == len(set(reads))
    assert {"acceptance.json", "run.yaml", "decisions.jsonl", "source.json"} <= set(reads)


def test_a_missing_or_malformed_preflight_is_not_current(prepared: Path) -> None:
    path = prepared / "preflight.json"
    path.write_text("{not json")
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert "preflight.json does not describe this bundle" in output
    path.write_text(json.dumps({"ready": True, "warnings": [1], "bundle": {}}))
    assert agentctl("review", str(prepared))[0] == 2
    path.unlink()
    assert agentctl("review", str(prepared))[0] == 2


def test_a_preflight_for_another_bundle_is_not_current(prepared: Path) -> None:
    report = json.loads((prepared / "preflight.json").read_text())
    report["bundle"]["content_sha256"] = "0" * 64
    (prepared / "preflight.json").write_text(json.dumps(report))
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert "preflight.json does not describe this bundle" in output


def test_removing_a_warning_from_preflight_does_not_hide_it(prepared: Path) -> None:
    report = json.loads((prepared / "preflight.json").read_text())
    assert report["warnings"]
    report["warnings"] = []
    (prepared / "preflight.json").write_text(json.dumps(report))
    code, output = agentctl("review", str(prepared))
    assert code == 0
    assert "protects no paths, so nothing pins the files it runs" in output


def test_control_characters_in_a_preflight_line_and_a_decision_are_removed(
    repo: Repo, tmp_path: Path
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    report = json.loads((out / "preflight.json").read_text())
    report["warnings"].append("from prepare \x1b[31mred\x07")
    (out / "preflight.json").write_text(json.dumps(report))
    output = agentctl("review", str(out))[1]
    assert "from prepare [31mred" in output
    assert "\x1b" not in output
    assert "\x07" not in output

    (out / "decisions.jsonl").write_text(
        json.dumps({"id": "shape", "summary": "Pick \x1b[2J one", "status": "open"}) + "\n"
    )
    code, output = agentctl("review", str(out))
    assert code == 2
    assert "\x1b" not in output
    assert "decision shape: Pick [2J one" in output


def test_a_directory_name_with_control_characters_says_to_type_the_command(
    repo: Repo, tmp_path: Path
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    odd = tmp_path / "hand\x1b[2Joff"
    out.rename(odd)
    code, output = agentctl("review", str(odd))
    assert code == 0, output
    assert "\x1b" not in output
    assert "type the command by hand" in output
    assert "agentctl submit" in output


def test_the_not_current_screen_and_its_json_agree(prepared: Path) -> None:
    (prepared / "acceptance.json").write_text("{}")
    code, printed = agentctl("review", str(prepared), "--json")
    document = json.loads(printed)
    assert code == 2
    assert document["status"] == "not_current"
    assert render(document) == agentctl("review", str(prepared))[1]


@pytest.mark.parametrize(
    ("mode", "sentence"),
    [
        ("pull_request_only", "A pull request is opened at once, once the run's checks pass."),
        (
            "auto_merge_after_checks",
            "A pull request is opened at once, once the run's checks pass.",
        ),
        ("on_request", "A pull request is opened only when you ask for one."),
    ],
)
def test_the_publication_sentence_is_the_same_in_both_places(
    repo: Repo, tmp_path: Path, mode: str, sentence: str
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    edit_run(out, "publication: pull_request_only", f"publication: {mode}")
    prepare(repo, out)
    output = " ".join(agentctl("review", str(out))[1].split())
    assert output.count(f"Nothing is merged. {sentence}") == 2
    assert (f"{mode} does not merge." in output) == (mode == "auto_merge_after_checks")


def test_a_check_that_shows_feedback_output_says_so_on_the_screen(
    prepared: Path, repo: Repo
) -> None:
    document = json.loads(agentctl("review", str(prepared), "--json")[1])
    checks = [check for task in document["tasks"] for check in task["checks"]]
    assert checks
    assert not any(check["feedback_shows_output"] for check in checks)
    assert "feedback shows the worker" not in render(document)
    checks[0]["feedback_shows_output"] = True
    assert "feedback shows the worker matched output" in render(document)


def test_sandbox_and_milestones_are_on_the_screen(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    edit_run(
        out,
        "  publication: pull_request_only\n",
        "  publication: pull_request_only\n  sandbox_deployment_profile: sandbox@1\n",
    )
    edit_run(
        out,
        "acceptance:\n",
        "milestones:\n  - id: first\n    title: Notes\n    tasks: [api, cli]\n"
        "  - id: second\n    title: Guide\n    tasks: [guide]\n    depends_on: [first]\n"
        "acceptance:\n",
    )
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert "sandbox deployment: sandbox@1 (the name selects nothing" in output
    assert "milestone first (Notes): api, cli" in output
    assert "milestone second (Guide): guide, after first" in output
    assert "2 milestones" in output
    assert "sandbox deployment: not authorized" not in output


def test_the_pull_request_text_is_on_the_screen_as_the_pull_request_will_have_it(
    repo: Repo, tmp_path: Path
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    edit_run(
        out,
        "brief: brief.md\n",
        "brief: brief.md\npull_title: 'feat: fix #12 for @owner'\n"
        "pull_description: 'Done </details> and SpareColour.lean, see #12.'\n",
    )
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert output.splitlines()[1:5] == [
        "",
        "PULL REQUEST",
        "  title: feat: fix 12 for owner",
        "  description: Done \\</details> and SpareColour.lean, see 12.",
    ]
    found = json.loads(agentctl("review", str(out), "--json")[1])["pull_request"]
    assert found == {
        "title": "feat: fix 12 for owner",
        "description": "Done \\</details> and SpareColour.lean, see 12.",
        "source": None,
        "closes": [],
    }


def test_the_source_and_the_closed_issues_are_on_the_screen(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    edit_run(out, 'schema_version: "1.0"', 'schema_version: "1.2"')
    edit_run(
        out,
        "brief: brief.md\n",
        "brief: brief.md\nwork_source: octo-org/example#7\ncloses: [7, 9]\n",
    )
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert "  source: octo-org/example#7" in output.splitlines()
    assert "  closes: #7, #9" in output.splitlines()
    found = json.loads(agentctl("review", str(out), "--json")[1])["pull_request"]
    assert found["source"] == "octo-org/example#7"
    assert found["closes"] == [7, 9]


def test_the_answer_default_wait_is_on_the_screen_only_when_set(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    plain = agentctl("review", str(out))[1]
    assert "default answer" not in plain
    assert (
        json.loads(agentctl("review", str(out), "--json")[1])["publication"]["answer_default_hours"]
        is None
    )
    edit_run(out, 'schema_version: "1.0"', 'schema_version: "1.3"')
    edit_run(out, "  deadline_hours:", "  answer_default_hours: 8\n  deadline_hours:")
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert "takes its default answer where it has one" in output
    assert "8 hours" in output
    found = json.loads(agentctl("review", str(out), "--json")[1])["publication"]
    assert found["answer_default_hours"] == 8


def test_a_handoff_without_pull_request_text_says_the_tasks_are_named(prepared: Path) -> None:
    output = agentctl("review", str(prepared))[1]
    assert output.splitlines()[1:4] == [
        "",
        "PULL REQUEST",
        "  no title or description was written; the pull request names the tasks instead",
    ]
    assert json.loads(agentctl("review", str(prepared), "--json")[1])["pull_request"] == {
        "title": None,
        "description": None,
        "source": None,
        "closes": [],
    }


def test_the_tier_choices_are_unknown_without_a_record_and_counted_with_one(
    prepared: Path, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "tiers chosen: unknown, no scoping record" in agentctl("review", str(prepared))[1]
    proved(repo, prepared, tmp_path, capsys)
    output = agentctl("review", str(prepared))[1]
    assert "tiers chosen: 0 by owner, 3 by default, 0 by advice" in output


def test_the_repository_line_says_what_was_compared(prepared: Path, repo: Repo) -> None:
    assert "repository not compared" in agentctl("review", str(prepared))[1]
    output = agentctl("review", str(prepared), "--repo", str(repo.root))[1]
    assert "repository HEAD matches the pinned commit" in output
    data = build(prepared, repo.root)
    data["where"]["checkpoint"] = True
    assert "working-tree changes since prepare are not detected" in render(data)


STRONG_SPEC = {
    "brief": "brief.md",
    "tasks": [
        {
            "id": "core",
            "kind": "code",
            "goal": "Add the reach function.",
            "writable_paths": ["src/**"],
            "checks": ["hidden"],
            "tier": "standard",
            "budget_usd": "2.50",
        },
        {
            "id": "api",
            "kind": "code",
            "goal": "Add the second reach.",
            "writable_paths": ["api/**"],
            "checks": ["has-reach"],
            "tier": "small",
            "budget_usd": "1.50",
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
            "id": "hidden",
            "argv": ["sh", "checks/hidden.sh"],
            "timeout_seconds": 30,
            "held_out": "hidden",
            "feedback_pattern": "case-[0-9]+: expected",
        },
    ],
}


def test_a_handoff_proved_without_allow_unproven_shows_strong_and_adequate(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    repo.write("tests/check.sh", "exit 1\n")
    repo.commit("add the check")
    spec = tmp_path / "spec"
    (spec / "hidden" / "checks").mkdir(parents=True)
    (spec / "hidden" / "checks" / "hidden.sh").write_text("echo case-1: expected 2\nexit 1\n")
    (spec / "brief.md").write_text("# Goal\n\nShip it.\n")
    (spec / "spec.yaml").write_text(yaml.safe_dump(STRONG_SPEC, sort_keys=False))
    out = tmp_path / "handoff"
    made = agentctl("init", str(spec / "spec.yaml"), "--out", str(out), "--repo", str(repo.root))
    assert made[0] == 0, made[1]
    prepare(repo, out)
    assert controller(["prove", str(out), "--runner", "local", "--json"]) == 0
    proof = tmp_path / "proof.json"
    proof.write_text(capsys.readouterr().out)
    code, output = agentctl("scope", str(out), "--proof", str(proof), "--chosen-by", "owner")
    assert code == 0, output
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert "check hidden  command  fails, strong" in output
    assert "check has-reach  command  fails, adequate" in output
    assert "  strength: strong, " in output
    assert "  strength: adequate, " in output
    assert "0 weak or unproven tasks" in output
    assert "tiers chosen: 2 by owner, 0 by default, 0 by advice" in output


def escalating(out: Path, pool: str, task: str) -> None:
    run = load_yaml((out / "run.yaml").read_text())
    run["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": task}
    run["budget"]["escalation_model_usd"] = pool
    (out / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))


@pytest.mark.parametrize(
    ("pool", "ceiling", "over"),
    [("12.00", "$18.00", "not over"), ("20.00", "$26.00", "over")],
)
def test_the_review_screen_counts_the_escalation_pool_in_the_ceiling_and_shows_it(
    repo: Repo, tmp_path: Path, pool: str, ceiling: str, over: str
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    escalating(out, pool, "10.00")
    prepare(repo, out)
    code, output = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == (1 if over == "over" else 0), output
    lines = output.splitlines()
    shown = f"escalation pool ${pool} for top-code@1, $10.00 per task"
    assert any(line.strip() == shown for line in lines)
    assert f"gross ceiling {ceiling}, {over} the $25 approval line" in output
    code, document = agentctl("review", str(out), "--repo", str(repo.root), "--json")
    assert code == (1 if over == "over" else 0), document
    money = json.loads(document)["money"]
    assert money["gross_ceiling_usd"] == ceiling.removeprefix("$")
    assert money["over_approval_line"] is (over == "over")
    assert money["escalation"] == {"pool_usd": pool, "to": "top-code@1", "task_budget_usd": "10.00"}
    assert f"ceiling {ceiling}" in output
    assert "attempts allowed: 2, then 2 on top-code@1" in output


def test_the_review_screen_of_a_handoff_without_the_block_has_no_pool_line(
    prepared: Path, repo: Repo
) -> None:
    code, output = agentctl("review", str(prepared), "--repo", str(repo.root))
    assert code == 0, output
    assert "escalation pool" not in output
    assert "then" not in output.split("attempts allowed")[1].splitlines()[0]
    code, document = agentctl("review", str(prepared), "--repo", str(repo.root), "--json")
    assert "escalation" not in json.loads(document)["money"]


def test_the_review_screen_warns_of_a_task_that_will_not_escalate(
    repo: Repo, tmp_path: Path
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    escalating(out, "12.00", "10.00")
    run = load_yaml((out / "run.yaml").read_text())
    run["execution"]["escalation"]["to"] = "grounded-writing@1"
    (out / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))
    prepare(repo, out)
    code, output = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 0, output
    assert "task guide already runs on grounded-writing@1 and will not escalate" in output
    assert "task api cannot escalate to grounded-writing@1, which is not a code tier" in output


def test_the_breaker_budget_is_on_the_screen_only_when_set(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    assert "break the result" not in agentctl("review", str(out))[1]
    shown = json.loads(agentctl("review", str(out), "--json")[1])
    assert shown["publication"]["breaker_budget_usd"] is None
    plain_ceiling = shown["money"]["gross_ceiling_usd"]
    edit_run(out, 'schema_version: "1.0"', 'schema_version: "1.4"')
    edit_run(
        out,
        '  verification_model_reserve_usd: "1.00"',
        '  verification_model_reserve_usd: "1.00"\n  breaker_model_usd: "1.20"',
    )
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert "tries to break the result, up to $1.20" in output
    found = json.loads(agentctl("review", str(out), "--json")[1])
    assert found["publication"]["breaker_budget_usd"] == "1.20"
    assert Decimal(found["money"]["gross_ceiling_usd"]) == Decimal(plain_ceiling) + Decimal("1.20")

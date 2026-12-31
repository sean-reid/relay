"""What review, prepare and submit say about a handoff that carries from an earlier run."""

import json
from pathlib import Path
from typing import Any

import pytest
from carry_support import WITHOUT_GUIDE, Clock, Edit, first
from slice_support import prepare_slice
from typer.testing import CliRunner

from relay_cli.carry import CarryFrom
from relay_cli.main import app
from relay_cli.review import build
from relay_cli.review_text import render
from relay_controller.session import Session
from relay_domain.carry import CARRY_FILE
from relay_store.backend import Backend, file_backend
from repo_fixture import Repo


@pytest.fixture
def files(tmp_path: Path) -> Backend:
    return file_backend(tmp_path / "store")


def agentctl(*args: str) -> tuple[int, str]:
    done = CliRunner().invoke(app, list(args))
    return done.exit_code, done.output


def slower(checks: dict[str, Any]) -> None:
    checks["checks"][0]["timeout_seconds"] = 31


def screen(
    repo: Repo, files: Backend, from_run: str, acceptance: Edit | None = None
) -> tuple[Path, dict[str, Any]]:
    directory, _ = prepare_slice(repo, acceptance=acceptance, carry_from=CarryFrom(from_run, files))
    return directory, build(directory, repo.root)


def assert_each_task_in_one_block(data: dict[str, Any]) -> None:
    carry = data["carry"]
    listed = [item["id"] for key in ("carried", "changed", "open") for item in carry[key]]
    assert sorted(listed) == sorted(task["id"] for task in data["tasks"])


def snapshot(*roots: Path) -> dict[str, bytes]:
    return {
        str(path): path.read_bytes() for root in roots for path in root.rglob("*") if path.is_file()
    }


def test_review_lists_what_is_carried_what_changed_and_what_is_open(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(files, repo, clock, WITHOUT_GUIDE)
    _, data = screen(repo, files, earlier)

    assert data["exit_code"] == 0, data
    carry = data["carry"]
    assert carry["state"] == "current"
    assert carry["from_run"] == earlier
    assert [item["id"] for item in carry["carried"]] == ["api", "cli"]
    assert carry["changed"] == []
    assert carry["open"] == [{"id": "guide", "reason": f"it was failed in run {earlier}"}]
    assert carry["spent_usd"] == "0.025"
    assert_each_task_in_one_block(data)
    text = render(data)
    assert "CARRY" in text
    assert "CARRIED (2)" in text
    assert "dependencies are compared when the run starts" in text
    assert "CHANGED (0)" in text
    assert "OPEN (1)" in text
    assert f"task guide: it was failed in run {earlier}" in text
    assert f"attempt api-1 of run {earlier}, $0.0125 spent there" in text


def test_review_names_why_a_task_that_was_accepted_runs_again(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(files, repo, clock)
    _, data = screen(repo, files, earlier, slower)

    carry = data["carry"]
    assert [item["id"] for item in carry["carried"]] == ["cli"]
    assert carry["changed"] == [
        {"id": "api", "reason": "check api-has-reach changed"},
        {"id": "guide", "reason": "its dependency api runs again"},
    ]
    assert carry["open"] == []
    assert_each_task_in_one_block(data)
    text = render(data)
    assert "task api: check api-has-reach changed" in text
    assert "task guide: its dependency api runs again" in text


def test_review_names_a_task_whose_dependencies_were_not_recorded(
    files: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as old:
        old.setattr(Session, "install_digests", lambda self: {})
        earlier = first(files, repo, clock)
    _, data = screen(repo, files, earlier)

    carry = data["carry"]
    assert carry["carried"] == []
    assert [item["reason"] for item in carry["changed"]] == [
        "its dependencies were not recorded",
        "its dependencies were not recorded",
        "its dependency api runs again",
    ]
    assert_each_task_in_one_block(data)
    assert "task api: its dependencies were not recorded" in render(data)


def test_the_ceiling_counts_the_tasks_that_run_and_the_old_spend_is_only_shown(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(files, repo, clock, WITHOUT_GUIDE)
    _, data = screen(repo, files, earlier)

    assert data["money"]["gross_ceiling_usd"] == "4.00"
    assert data["agreeing"]["gross_ceiling_usd"] == "4.00"
    assert data["agreeing"]["submit_flags"][-2:] == ["--from-run", earlier]
    assert "gross ceiling $4.00" in render(data)
    assert "$0.025 spent there" in render(data)


def test_a_screen_without_a_carry_record_has_no_carry_section(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    directory, _ = prepare_slice(repo)
    data = build(directory, repo.root)
    assert data["carry"]["state"] == "absent"
    assert "CARRY" not in render(data)
    assert data["money"]["gross_ceiling_usd"] == "6.00"


def test_review_and_submit_refuse_a_bundle_that_carries_from_another_run(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(files, repo, clock)
    directory, _ = screen(repo, files, earlier)

    shown = build(directory, repo.root, None, "aaaaaaaa")
    assert shown["status"] == "not_current"
    assert f"it carries from run {earlier}" in shown["reasons"][0]
    assert build(directory, repo.root, None, earlier[:8])["status"] == "ready"
    code, output = agentctl(
        "submit", str(directory), "--store", str(files.scratch.root), "--from-run", "aaaaaaaa"
    )
    assert code == 1
    assert f"it carries from run {earlier}" in output

    plain, _ = prepare_slice(repo, acceptance=slower)
    code, output = agentctl(
        "submit", str(plain), "--store", str(files.scratch.root), "--from-run", earlier
    )
    assert code == 1
    assert "it has no carry record" in output


def test_a_carry_record_of_another_commit_is_refused_until_prepare_runs_again(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(files, repo, clock)
    directory, _ = screen(repo, files, earlier)
    repo.write("README.md", "# demo\n\nmoved\n")
    repo.git("add", "README.md")
    repo.git("commit", "--quiet", "--message", "move the source")

    code, output = agentctl("prepare", str(directory), "--repo", str(repo.root))
    assert code == 1
    assert f"{CARRY_FILE} describes commit" in output
    code, output = agentctl(
        "prepare",
        str(directory),
        "--repo",
        str(repo.root),
        "--from-run",
        earlier,
        "--store",
        str(files.scratch.root),
    )
    assert code == 0, output
    shown = json.loads(agentctl("review", str(directory), "--json")[1])
    assert shown["carry"]["from_run"] == earlier


def test_prepare_from_a_run_the_store_does_not_hold_says_so(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    first(files, repo, clock)
    directory, _ = prepare_slice(repo)
    code, output = agentctl(
        "prepare",
        str(directory),
        "--repo",
        str(repo.root),
        "--from-run",
        "ffffffff",
        "--store",
        str(files.scratch.root),
    )
    assert code == 1
    assert "--from-run ffffffff: no run ffffffff" in output


def test_the_command_prints_the_same_carry_block_as_the_screen_data(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(files, repo, clock, WITHOUT_GUIDE)
    directory, data = screen(repo, files, earlier)
    code, output = agentctl("review", str(directory), "--json", "--repo", str(repo.root))
    assert code == 0, output
    assert json.loads(output)["carry"] == data["carry"]


def test_review_with_from_run_writes_nothing_and_leaves_the_store_as_it_was(
    files: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(files, repo, clock)
    directory, _ = screen(repo, files, earlier)
    before = snapshot(directory, files.scratch.root)

    code, output = agentctl(
        "review", str(directory), "--from-run", earlier, "--store", str(files.scratch.root)
    )

    assert code == 0, output
    assert snapshot(directory, files.scratch.root) == before

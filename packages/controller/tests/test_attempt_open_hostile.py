"""A commit a worker made cannot make agentctl attempt open write outside its directory or run a
program."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from slice_support import Clock, planting, submit_slice_to
from typer.testing import CliRunner

from bundle_fixture import seam
from relay_cli.attempt import OpenError, write_inside
from relay_cli.main import app
from relay_controller.local import carry
from relay_store.local import LocalStore
from repo_fixture import Repo

Plant = Callable[[Path], None]


def opened(
    store: LocalStore, repo: Repo, clock: Clock, tmp_path: Path, plant: Plant
) -> tuple[str, Path, list[str]]:
    run_id = submit_slice_to(repo, store, store)
    carry(*seam(store), run_id, planting(api=plant), clock)
    where = tmp_path / "opened"
    args = ["attempt", "open", run_id, "api", "1", "--store", str(store.root)]
    return run_id, where, [*args, "--repo", str(repo.root), "--into", str(where)]


def linking(name: str, target: Path) -> Plant:
    def plant(tree: Path) -> None:
        (tree / "src").mkdir(exist_ok=True)
        (tree / "src" / "api.txt").write_text("changed\n")
        os.symlink(target, tree / name)

    return plant


@pytest.mark.parametrize("name", [".relay-attempt", "RELAY-ATTEMPT.md", "relay-attempt.md"])
def test_a_commit_that_tracks_a_name_the_command_writes_is_refused(
    store: LocalStore, repo: Repo, clock: Clock, tmp_path: Path, name: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    _, where, args = opened(store, repo, clock, tmp_path, linking(name, outside))
    done = CliRunner().invoke(app, args)
    assert done.exit_code == 1, done.output
    assert "a name this command writes to" in done.output
    assert list(outside.iterdir()) == []
    assert not where.exists()


def test_a_write_never_follows_a_link_out_of_the_directory(tmp_path: Path) -> None:
    directory, outside = tmp_path / "checkout", tmp_path / "outside"
    directory.mkdir()
    outside.mkdir()
    (outside / "rc").write_text("mine\n")
    os.symlink(outside, directory / ".relay-attempt")
    os.symlink(outside / "rc", directory / "RELAY-ATTEMPT.md")
    with pytest.raises(OpenError):
        write_inside(directory, ".relay-attempt/logs/unit.log", b"x")
    with pytest.raises(OpenError):
        write_inside(directory, "RELAY-ATTEMPT.md", "x")
    assert (outside / "rc").read_text() == "mine\n"
    assert list(outside.iterdir()) == [outside / "rc"]


def test_a_filter_the_owner_has_configured_does_not_run_on_the_checkout(
    store: LocalStore, repo: Repo, clock: Clock, tmp_path: Path
) -> None:
    marker = tmp_path / "ran"

    def plant(tree: Path) -> None:
        (tree / "src").mkdir(exist_ok=True)
        (tree / "src" / "api.txt").write_text("changed\n")
        (tree / ".gitattributes").write_text("* filter=evil\n")

    smudge = f"sh -c 'touch {marker}; cat'"
    subprocess.run(["git", "config", "--global", "filter.evil.smudge", smudge], check=True)
    subprocess.run(["git", "config", "--global", "filter.evil.required", "false"], check=True)
    _, where, args = opened(store, repo, clock, tmp_path, plant)
    done = CliRunner().invoke(app, args)
    assert done.exit_code == 0, done.output
    assert not marker.exists()
    assert (where / ".gitattributes").read_text() == "* filter=evil\n"
    control = tmp_path / "control"
    subprocess.run(["git", "clone", "--quiet", str(where), str(control)], check=True)
    assert marker.exists()


def test_a_write_that_the_filesystem_refuses_is_an_open_error(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("not a directory\n")
    with pytest.raises(OpenError, match="cannot write"):
        write_inside(tmp_path / "file", "logs/unit.log", b"x")

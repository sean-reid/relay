"""A run's git workspace is deleted once the run is over, and never before."""

import errno
import fcntl
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from loop_support import Shop

from relay_controller.reclaim import Reclaimer
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, is_terminal

ENDED = [state for state in RunState if is_terminal(state)]
LIVE = [state for state in RunState if not is_terminal(state)]


def plant(shop: Shop, run_id: str) -> Path:
    """A workspace as a carry leaves one: a bare repository and a tree with a file."""
    root = shop.backend.scratch.workspace(run_id)
    (root / "repo.git").mkdir(parents=True)
    (root / "repo.git" / "HEAD").write_text("ref: refs/heads/main\n")
    (root / "trees" / "one").mkdir(parents=True)
    (root / "trees" / "one" / "file.txt").write_text("work\n")
    return root


def record(shop: Shop, name: str, state: RunState) -> RunRecord:
    return shop.records.run(shop.submit(name)).model_copy(update={"state": state})


def sweep(shop: Shop, *runs: RunRecord, limit: int = 50) -> int:
    return Reclaimer(lambda line: None, limit).sweep(shop.backend.scratch, runs)


def test_terminal_states_are_the_ones_the_sweep_removes() -> None:
    assert set(ENDED) == {
        RunState.MERGED,
        RunState.COMPLETED_WITH_PR,
        RunState.INCOMPLETE,
        RunState.FAILED,
        RunState.CANCELLED,
    }


@pytest.mark.parametrize("state", ENDED)
def test_the_workspace_of_a_finished_run_is_removed(shop: Shop, state: RunState) -> None:
    run = record(shop, "done", state)
    root = plant(shop, run.run_id)
    assert sweep(shop, run) == 1
    assert not root.exists()
    assert shop.records.run(run.run_id).run_id == run.run_id
    assert sweep(shop, run) == 0


@pytest.mark.parametrize("state", LIVE)
def test_the_workspace_of_a_live_run_is_kept(shop: Shop, state: RunState) -> None:
    run = record(shop, "live", state)
    root = plant(shop, run.run_id)
    assert sweep(shop, run) == 0
    assert (root / "trees" / "one" / "file.txt").is_file()


def test_only_the_finished_runs_workspace_goes(shop: Shop) -> None:
    over = record(shop, "over", RunState.FAILED)
    going = record(shop, "going", RunState.RUNNING)
    over_root, going_root = plant(shop, over.run_id), plant(shop, going.run_id)
    unknown = plant(shop, "not-a-run")
    assert sweep(shop, over, going) == 1
    assert not over_root.exists()
    assert going_root.is_dir()
    assert unknown.is_dir()


def test_a_symlink_inside_a_workspace_is_removed_and_its_target_stays(
    shop: Shop, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep\n")
    run = record(shop, "link", RunState.CANCELLED)
    root = plant(shop, run.run_id)
    os.symlink(outside, root / "trees" / "escape")
    os.symlink(outside / "precious.txt", root / "trees" / "file-link")
    assert sweep(shop, run) == 1
    assert not root.exists()
    assert (outside / "precious.txt").read_text() == "keep\n"


def test_a_workspace_that_is_itself_a_symlink_is_unlinked_not_entered(
    shop: Shop, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep\n")
    run = record(shop, "top", RunState.MERGED)
    root = shop.backend.scratch.workspace(run.run_id)
    root.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, root)
    assert sweep(shop, run) == 1
    assert not root.is_symlink()
    assert (outside / "precious.txt").read_text() == "keep\n"


def test_a_removal_that_fails_is_reported_once_and_tried_again(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = record(shop, "stuck", RunState.FAILED)
    root = plant(shop, run.run_id)
    real = shutil.rmtree

    def refuse(path: Any, *rest: Any, **named: Any) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy", str(path))

    monkeypatch.setattr(shutil, "rmtree", refuse)
    said: list[str] = []
    reclaimer = Reclaimer(said.append)
    scratch = shop.backend.scratch
    assert reclaimer.sweep(scratch, [run]) == 0
    assert reclaimer.sweep(scratch, [run]) == 0
    assert len(said) == 1
    assert run.run_id in said[0]
    assert str(root) in said[0]
    assert f"errno {errno.EBUSY}" in said[0]
    assert "Device or resource busy" in said[0]
    assert root.is_dir()
    monkeypatch.setattr(shutil, "rmtree", real)
    assert reclaimer.sweep(scratch, [run]) == 1
    assert not root.exists()


def test_a_permission_error_opens_the_tree_up_and_tries_once_more(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = record(shop, "locked", RunState.FAILED)
    root = plant(shop, run.run_id)
    real = shutil.rmtree
    calls: list[Path] = []
    opened: list[Path] = []

    def once(path: Any, *rest: Any, **named: Any) -> None:
        calls.append(path)
        if len(calls) == 1:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        real(path, *rest, **named)

    monkeypatch.setattr(shutil, "rmtree", once)
    monkeypatch.setattr("relay_controller.reclaim.open_up", opened.append)
    assert sweep(shop, run) == 1
    assert opened == [root]
    assert len(calls) == 2
    assert not root.exists()


def test_each_cycle_removes_no_more_than_the_limit_and_the_rest_follow(shop: Shop) -> None:
    runs = [record(shop, f"old-{n}", RunState.MERGED) for n in range(5)]
    roots = [plant(shop, run.run_id) for run in runs]
    reclaimer = Reclaimer(lambda line: None, limit=2)
    scratch = shop.backend.scratch
    assert reclaimer.sweep(scratch, runs) == 2
    assert sum(root.exists() for root in roots) == 3
    assert reclaimer.sweep(scratch, runs) == 2
    assert reclaimer.sweep(scratch, runs) == 1
    assert not any(root.exists() for root in roots)


def test_a_cleanup_that_cannot_list_the_workspaces_costs_the_cycle_nothing(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = shop.submit("goes on")
    said: list[str] = []
    real = Path.iterdir

    def broken(self: Path) -> Any:
        if self.name == "work":
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real(self)

    plant(shop, run_id)
    monkeypatch.setattr(Path, "iterdir", broken)
    assert shop.loop(say=said.append) == 0
    assert not any("could not be listed" in line for line in said)
    assert any("was not removed" in line for line in said)
    assert any("step" in line or run_id in line for line in said)


def test_a_run_a_controller_holds_is_left_for_the_next_cycle(shop: Shop) -> None:
    run = record(shop, "held", RunState.FAILED)
    root = plant(shop, run.run_id)
    with shop.backend.scratch.controller_lock(run.run_id).open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        assert sweep(shop, run) == 0
        assert root.is_dir()
    assert sweep(shop, run) == 1


def test_a_published_run_keeps_its_workspace_until_the_cycle_after_it_publishes(
    shop: Shop,
) -> None:
    run_id = shop.submit("publishes")
    shop.until(lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR)
    assert shop.pushed(run_id) is not None
    assert shop.holds_workspace(run_id)
    shop.loop()
    assert not shop.backend.scratch.workspace(run_id).exists()
    assert shop.state(run_id) is RunState.COMPLETED_WITH_PR


def test_a_run_that_ended_while_the_worker_was_down_is_cleaned_at_the_next_start(
    shop: Shop,
) -> None:
    run_id = shop.submit("down")
    shop.until(lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR)
    shop.loop()
    root = plant(shop, run_id)
    assert shop.loop() == 0
    assert not root.exists()


def test_a_run_waiting_to_publish_is_not_cleaned_by_the_loop(shop: Shop) -> None:
    run_id = shop.submit("waits", lambda run: run["policy"].update(publication="on_request"))
    shop.until(lambda: shop.state(run_id) is RunState.PUBLISHING)
    shop.loop()
    shop.loop()
    assert shop.state(run_id) is RunState.PUBLISHING
    assert shop.holds_workspace(run_id)

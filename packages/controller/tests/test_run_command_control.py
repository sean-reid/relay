"""`relay-controller run` honours what the owner asked of the run, without the loop."""

import pytest
from control_support import ask
from slice_support import OWNER, SLICE, T0, Submit

from relay_controller.main import main
from relay_domain.control import Wanted
from relay_domain.states import RunState
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl


def command(store: LocalStore, run_id: str) -> list[str]:
    return ["run", run_id, "--store", str(store.root), "--script", str(SLICE / "script.json")]


def test_a_pending_pause_leaves_the_run_paused_and_the_command_succeeds(
    store: LocalStore, submit_slice: Submit, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_slice()
    ask(store, run_id, Wanted.PAUSED, lambda: T0)
    assert main(command(store, run_id)) == 0
    assert capsys.readouterr().out == f"run {run_id}  paused\n"
    assert store.run(run_id).state is RunState.PAUSED
    assert not store.tasks(run_id)


def test_a_pending_cancel_ends_the_run_cancelled(
    store: LocalStore, submit_slice: Submit, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_slice()
    ask(store, run_id, Wanted.CANCELLED, lambda: T0)
    assert main(command(store, run_id)) == 0
    assert capsys.readouterr().out == f"run {run_id}  cancelled\n"
    assert store.run(run_id).state is RunState.CANCELLED


def test_a_paused_store_does_no_work_for_the_command(
    store: LocalStore, submit_slice: Submit, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_slice()
    LocalControl(store).set_store(True, OWNER, T0)
    assert main(command(store, run_id)) == 1
    assert capsys.readouterr().out == f"run {run_id}  queued\n"
    assert not store.tasks(run_id)

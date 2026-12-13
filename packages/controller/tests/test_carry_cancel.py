"""A task a cancel accepted without a bundle is not carried from."""

import pytest
from carry_support import again, record_of
from control_support import ask, broken, go, once
from question_support import Ticking
from slice_support import Submit, stop_at

from relay_domain.control import Wanted
from relay_domain.states import RunState, TaskState
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from repo_fixture import Repo


def test_a_task_accepted_on_the_cancel_path_has_no_bundle_and_runs_again(
    store: LocalStore, repo: Repo, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(), Ticking()
    with monkeypatch.context() as patched:
        stop_at(patched, "_accept_task")
        with pytest.raises(KeyboardInterrupt):
            once(store, run_id, clock)
    ask(store, run_id, Wanted.CANCELLED, clock)
    assert go(store, run_id, clock, broken).state is RunState.CANCELLED
    (api,) = (task for task in store.tasks(run_id) if task.task_id == "api")
    assert (api.state, api.bundle) == (TaskState.ACCEPTED, None)

    found = record_of(file_backend(store.root), again(file_backend(store.root), repo, run_id))

    assert found.carried == ()
    reasons = {item.id: (item.reason, item.changed) for item in found.open}
    assert reasons["api"] == ("no bundle of its commit was kept", True)
    assert reasons["cli"] == (f"it was cancelled in run {run_id}", False)

from pathlib import Path

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_store.local import LocalStore
from relay_store.scratch import Scratch


def test_the_file_store_keeps_its_directories_where_older_stores_have_them(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    root = store.root
    assert store.scratch.run_directory(run_id) == root / "runs" / run_id
    assert (root / "runs" / run_id / "run.json").is_file()
    assert store.scratch.workspace(run_id) == root / "work" / run_id
    assert store.scratch.controller_lock(run_id) == root / "runs" / run_id / "controller.lock"
    assert store.scratch.worker_lock() == root / "worker.lock"


def test_locks_make_their_directories(tmp_path: Path) -> None:
    scratch = Scratch(tmp_path / "work")
    run_id = "11111111-2222-4333-8444-555555555555"
    assert scratch.controller_lock(run_id).parent.is_dir()
    assert scratch.worker_lock().parent.is_dir()
    assert not scratch.workspace(run_id).exists()


def test_recover_leaves_a_directory_without_a_journal_alone(tmp_path: Path) -> None:
    scratch = Scratch(tmp_path / "work")
    run_id = "11111111-2222-4333-8444-555555555555"
    scratch.recover(run_id)
    assert not scratch.run_directory(run_id).exists()

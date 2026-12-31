from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from bundle_fixture import Bundle
from records_fixture import CONTROLLER, move, submit_run
from relay_domain.states import RunState
from relay_publish.publish import MILESTONES_REFUSED, PublishError, RefusedError, publish
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore

NOW = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
MILESTONES = [
    {"id": "core", "title": "Core", "tasks": ["rust-implementation", "lean-proof"]},
    {"id": "docs", "title": "Docs", "tasks": ["documentation"], "depends_on": ["core"]},
]


class Nothing:
    def find(self, *_: object) -> tuple[()]:
        raise AssertionError("a refused run reached GitHub")

    def open(self, *_: object) -> str:
        raise AssertionError("a refused run reached GitHub")


def publishing(tmp_path: Path, milestones: bool) -> tuple[LocalStore, str]:
    bundle = Bundle()
    if milestones:
        manifest = yaml.safe_load(bundle.files["run.yaml"].decode())
        manifest["milestones"] = MILESTONES
        bundle.files["run.yaml"] = yaml.safe_dump(manifest, sort_keys=False).encode()
    store = LocalStore(tmp_path / "store")
    bundle.store_in(store)
    run_id = submit_run(store, bundle)
    run = store.run(run_id)
    for target in (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING):
        run = move(store, run, target)
    return store, run_id


def attempt(store: LocalStore, run_id: str, tmp_path: Path) -> None:
    publish(
        store,
        store,
        store.scratch,
        run_id,
        Nothing(),
        CONTROLLER,
        NOW,
        remote=str(tmp_path / "remote.git"),
        evidence=FileEvidence(store.scratch),
    )


def test_a_run_with_milestones_is_refused_before_anything_is_pushed(tmp_path: Path) -> None:
    store, run_id = publishing(tmp_path, milestones=True)
    with pytest.raises(RefusedError) as raised:
        attempt(store, run_id, tmp_path)
    assert str(raised.value) == MILESTONES_REFUSED
    assert store.run(run_id).state is RunState.PUBLISHING
    assert not (tmp_path / "remote.git").exists()


def test_a_run_without_milestones_goes_past_the_check(tmp_path: Path) -> None:
    store, run_id = publishing(tmp_path, milestones=False)
    with pytest.raises(PublishError) as raised:
        attempt(store, run_id, tmp_path)
    assert str(raised.value) == f"run {run_id} has no combined change"

"""A record or manifest on the file store that does not load raises a damage error."""

import json

import pytest

from bundle_fixture import Bundle
from records_fixture import damage_run, make_task, submit_run
from relay_store.errors import DamagedManifestError, DamagedRecordError
from relay_store.local import MANIFEST_FILE, LocalStore


def stored(store: LocalStore, bundle: Bundle) -> str:
    return bundle.store_in(store)


def test_a_manifest_with_a_field_this_release_lacks_is_damaged_and_newer(
    store: LocalStore, bundle: Bundle
) -> None:
    content = stored(store, bundle)
    path = store._inputs(content) / MANIFEST_FILE
    path.chmod(0o644)
    path.write_text(json.dumps({**json.loads(path.read_text()), "from_a_newer_release": 1}))
    with pytest.raises(DamagedManifestError) as caught:
        store.manifest(content)
    assert caught.value.newer is True


def test_a_manifest_that_does_not_parse_is_damaged_and_not_newer(
    store: LocalStore, bundle: Bundle
) -> None:
    content = stored(store, bundle)
    path = store._inputs(content) / MANIFEST_FILE
    path.chmod(0o644)
    path.write_text("{")
    with pytest.raises(DamagedManifestError) as caught:
        store.manifest(content)
    assert caught.value.newer is False


def test_a_run_record_and_a_task_record_that_do_not_load_are_damaged_records(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    task = make_task(store, run_id)
    (store._run_directory(run_id) / "tasks" / task.task_id / "task.json").write_text("{")
    with pytest.raises(DamagedRecordError):
        store.tasks(run_id)
    damage_run(store, run_id)
    with pytest.raises(DamagedRecordError, match="the record of run"):
        store.run(run_id)

import io
import json
import os
import threading
from datetime import UTC, datetime, timedelta

import pytest
from older_release import OldAcceptanceManifest
from pydantic import ValidationError

from bundle_fixture import COMMIT, Bundle, submit_stored
from relay_domain.events import Actor, ActorKind
from relay_domain.hashing import manifest_hash
from relay_domain.states import RunState
from relay_store import verify
from relay_store.claims import Claim
from relay_store.errors import IdempotencyConflictError, StoreError, UnknownRunError, UploadError
from relay_store.local import LEFTOVER_SECONDS, LocalStore
from relay_store.records import resolve

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")


def test_a_verified_upload_is_kept_under_its_content_hash(
    store: LocalStore, bundle: Bundle
) -> None:
    index = store.finalize(bundle.upload(store))
    kept = store.root / "inputs" / index.content_sha256
    assert store.index(index.content_sha256) == index == bundle.index()
    for path, data in bundle.files.items():
        stored = store.input_file(index.content_sha256, path)
        assert stored == kept / "files" / path
        assert stored.read_bytes() == data
        assert stored.stat().st_mode & 0o222 == 0
    manifest = store.manifest(index.content_sha256)
    assert manifest_hash(manifest) == index.manifest_sha256
    assert (kept / "manifest.json").read_bytes().count(b"\n") == 1
    assert not any((store.root / "uploads").iterdir())


def test_bytes_that_differ_from_the_declaration_are_refused(
    store: LocalStore, bundle: Bundle
) -> None:
    upload_id = store.open_upload(bundle.index())
    with pytest.raises(UploadError, match=r"brief\.md does not match the bundle index"):
        store.put(upload_id, "brief.md", io.BytesIO(b"# Goal\n\nSomething else.\n"))
    with pytest.raises(UploadError, match=r"extra\.txt is not in the bundle index"):
        store.put(upload_id, "extra.txt", io.BytesIO(b"x"))
    assert not (store.root / "uploads" / upload_id / "files" / "brief.md").exists()


def test_an_incomplete_upload_is_not_kept(store: LocalStore, bundle: Bundle) -> None:
    upload_id = store.open_upload(bundle.index())
    for path, data in bundle.files.items():
        if path not in ("brief.md", "attachments/notes.pdf"):
            store.put(upload_id, path, io.BytesIO(data))
    with pytest.raises(UploadError) as refused:
        store.finalize(upload_id)
    assert refused.value.problems == [
        "attachments/notes.pdf was not uploaded",
        "brief.md was not uploaded",
    ]
    assert not (store.root / "inputs").exists()
    with pytest.raises(StoreError, match="no upload"):
        store.finalize(upload_id)


def test_a_file_altered_after_upload_is_caught_at_finalize(
    store: LocalStore, bundle: Bundle
) -> None:
    upload_id = bundle.upload(store)
    (store.root / "uploads" / upload_id / "files" / "brief.md").write_bytes(b"swapped\n")
    (store.root / "uploads" / upload_id / "files" / "planted.sh").write_bytes(b"#!/bin/sh\n")
    with pytest.raises(UploadError) as refused:
        store.finalize(upload_id)
    assert refused.value.problems == [
        "brief.md does not match the bundle index",
        "planted.sh is not in the bundle index",
    ]


def _edit_source(bundle: Bundle, **changes: object) -> None:
    source = json.loads(bundle.files["source.json"]) | changes
    bundle.files["source.json"] = json.dumps(source).encode()


def test_a_consistent_index_over_inconsistent_contents_is_refused(
    store: LocalStore, bundle: Bundle
) -> None:
    other = "2" * 40
    _edit_source(bundle, commit=other, base_commit=other, source_bundle_sha256="0" * 64)
    extra = {"id": "error-type", "summary": "Result or panic?", "status": "open"}
    bundle.files["decisions.jsonl"] += json.dumps(extra).encode() + b"\n"
    bundle.files["context.json"] = json.dumps(
        {"schema_version": "1.0", "tasks": {"other-task": []}}
    ).encode()
    bundle.files["notes.txt"] = b"stray\n"
    del bundle.files["brief.md"]
    with pytest.raises(UploadError) as refused:
        store.finalize(bundle.upload(store))
    assert refused.value.problems == [
        "context names unknown task other-task",
        "brief.md is not in the bundle",
        "decision error-type is still open: Result or panic?",
        f"source.json records commit {other}, run.yaml names {COMMIT}",
        "source.bundle does not have the hash source.json records",
        "notes.txt is not part of a bundle",
    ]


def test_an_index_with_another_manifest_hash_is_refused(store: LocalStore, bundle: Bundle) -> None:
    upload_id = bundle.upload(store, bundle.index(manifest_sha256="0" * 64))
    with pytest.raises(UploadError, match="does not have the manifest hash the index records"):
        store.finalize(upload_id)


def test_an_unreadable_manifest_is_refused(store: LocalStore, bundle: Bundle) -> None:
    bundle.files["run.yaml"] = b"schema_version: [unclosed\n"
    upload_id = bundle.upload(store, bundle.index(manifest_sha256="0" * 64))
    with pytest.raises(UploadError, match=r"^run\.yaml: "):
        store.finalize(upload_id)


def test_the_same_content_uploaded_twice_is_kept_once(store: LocalStore, bundle: Bundle) -> None:
    first = bundle.store_in(store)
    assert bundle.store_in(store) == first
    assert [path.name for path in (store.root / "inputs").iterdir()] == [first]
    assert not any((store.root / "uploads").iterdir())


def test_submitting_queues_a_run_with_its_event(store: LocalStore, bundle: Bundle) -> None:
    content = bundle.store_in(store)
    submission = submit_stored(store, content, "key-1", OWNER, T0)
    run = submission.run
    assert submission.created
    assert (run.state, run.version) == (RunState.QUEUED, 1)
    assert (run.input_revision, run.source_commit) == (content, COMMIT)
    assert run.deadline_at == T0 + timedelta(hours=72)
    assert store.run(run.run_id) == run
    assert resolve(store, run.run_id[:8]) == run.run_id

    (event,) = store.events(run.run_id)
    assert (event.run_id, event.actor) == (run.run_id, OWNER)
    assert (event.prior_state, event.new_state, event.new_version) == ("ready", "queued", 1)
    assert event.input_revision == content


def test_the_same_key_returns_the_same_run(store: LocalStore, bundle: Bundle) -> None:
    content = bundle.store_in(store)
    first = submit_stored(store, content, "key-1", OWNER, T0)
    again = submit_stored(store, content, "key-1", OWNER, T0 + timedelta(hours=1))
    assert not again.created
    assert again.run == first.run
    assert store.existing("key-1", content) == first.run
    assert len(store.events(first.run.run_id)) == 1
    assert [path.name for path in (store.root / "runs").iterdir()] == [first.run.run_id]


def test_a_new_key_queues_the_same_content_again(store: LocalStore, bundle: Bundle) -> None:
    content = bundle.store_in(store)
    first = submit_stored(store, content, "key-1", OWNER, T0)
    second = submit_stored(store, content, "key-2", OWNER, T0)
    assert second.created
    assert second.run.run_id != first.run.run_id
    assert second.run.input_revision == first.run.input_revision


def test_a_key_reused_for_different_content_is_a_conflict(
    store: LocalStore, bundle: Bundle
) -> None:
    content = bundle.store_in(store)
    first = submit_stored(store, content, "key-1", OWNER, T0)
    bundle.files["brief.md"] += b"\nOne more requirement.\n"
    changed = bundle.store_in(store)
    assert changed != content
    with pytest.raises(IdempotencyConflictError, match=first.run.run_id):
        submit_stored(store, changed, "key-1", OWNER, T0)
    with pytest.raises(IdempotencyConflictError):
        store.existing("key-1", changed)
    assert [path.name for path in (store.root / "runs").iterdir()] == [first.run.run_id]


def test_a_claim_left_without_its_run_is_completed_by_the_retry(
    store: LocalStore, bundle: Bundle
) -> None:
    content = bundle.store_in(store)
    claim = Claim(
        key="key-1", content_sha256=content, run_id="11111111-2222-4333-8444-555555555555"
    )
    path = store._key_path("key-1")
    path.parent.mkdir(parents=True)
    path.write_text(claim.model_dump_json())
    assert store.existing("key-1", content) is None
    submission = submit_stored(store, content, "key-1", OWNER, T0)
    assert submission.created
    assert submission.run.run_id == claim.run_id


def test_concurrent_submissions_of_one_key_make_one_run(store: LocalStore, bundle: Bundle) -> None:
    content = bundle.store_in(store)
    start = threading.Barrier(8)
    results = []

    def submit() -> None:
        start.wait()
        results.append(submit_stored(store, content, "key-1", OWNER, T0))

    threads = [threading.Thread(target=submit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({result.run.run_id for result in results}) == 1
    assert [result.created for result in results].count(True) == 1
    assert len(list((store.root / "runs").iterdir())) == 1
    assert len(list((store.root / "keys").iterdir())) == 1


def test_inputs_must_be_stored_before_a_run_refers_to_them(store: LocalStore) -> None:
    with pytest.raises(StoreError, match="no inputs"):
        submit_stored(store, "a" * 64, "key-1", OWNER, T0)
    assert not (store.root / "keys").exists()


@pytest.mark.parametrize("key", ["", "two words", "x" * 256])
def test_a_malformed_key_is_refused_before_anything_is_written(
    store: LocalStore, bundle: Bundle, key: str
) -> None:
    content = bundle.store_in(store)
    with pytest.raises(ValidationError):
        submit_stored(store, content, key, OWNER, T0)
    assert not (store.root / "keys").exists()
    assert not (store.root / "runs").exists()


@pytest.mark.parametrize("reference", ["", "abc", "../inputs", "zzzzzzzz", "0000000000"])
def test_an_unknown_run_reference_is_an_error(
    store: LocalStore, bundle: Bundle, reference: str
) -> None:
    submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0)
    with pytest.raises(UnknownRunError):
        store.run(reference)


def test_an_ambiguous_prefix_asks_for_more(store: LocalStore, bundle: Bundle) -> None:
    content = bundle.store_in(store)
    for number in (1, 2):
        claim = Claim(
            key=f"key-{number}",
            content_sha256=content,
            run_id=f"aaaaaaaa-000{number}-4000-8000-000000000000",
        )
        path = store._key_path(claim.key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(claim.model_dump_json())
        submit_stored(store, content, claim.key, OWNER, T0)
    with pytest.raises(UnknownRunError, match="matches 2 runs"):
        resolve(store, "aaaaaaaa")
    assert store.run(resolve(store, "aaaaaaaa-0001")).idempotency_key == "key-1"


def test_a_key_held_by_an_unfinished_submission_says_so(store: LocalStore, bundle: Bundle) -> None:
    content = bundle.store_in(store)
    claim = Claim(
        key="key-1", content_sha256="b" * 64, run_id="11111111-2222-4333-8444-555555555555"
    )
    path = store._key_path("key-1")
    path.parent.mkdir(parents=True)
    path.write_text(claim.model_dump_json())
    with pytest.raises(IdempotencyConflictError, match="a submission that did not finish"):
        submit_stored(store, content, "key-1", OWNER, T0)
    assert not (store.root / "runs").exists()


def test_a_damaged_claim_cannot_point_outside_the_runs(store: LocalStore, bundle: Bundle) -> None:
    content = bundle.store_in(store)
    path = store._key_path("key-1")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"key": "key-1", "content_sha256": content, "run_id": "../inputs"}))
    with pytest.raises(ValidationError):
        submit_stored(store, content, "key-1", OWNER, T0)


def test_leftovers_of_an_interrupted_write_are_not_runs(store: LocalStore, bundle: Bundle) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    (store.root / "runs" / ".0123abcd").mkdir()
    (store.root / "keys" / ".0123abcd").write_text("{")
    assert resolve(store, run.run_id[:8]) == run.run_id
    with pytest.raises(UnknownRunError):
        store.run(".0123abcd")
    assert not submit_stored(store, run.input_revision, "key-1", OWNER, T0).created


def test_abandoning_twice_is_harmless(store: LocalStore, bundle: Bundle) -> None:
    upload_id = bundle.upload(store)
    store.abandon(upload_id)
    store.abandon(upload_id)
    store.abandon("../inputs")
    assert not any((store.root / "uploads").iterdir())


def test_concurrent_submissions_of_one_key_with_different_content_have_one_winner(
    store: LocalStore, bundle: Bundle
) -> None:
    first = bundle.store_in(store)
    bundle.files["brief.md"] += b"\nOne more requirement.\n"
    second = bundle.store_in(store)
    start = threading.Barrier(8)
    won: list[str] = []
    refused: list[IdempotencyConflictError] = []

    def submit(content: str) -> None:
        start.wait()
        try:
            won.append(submit_stored(store, content, "key-1", OWNER, T0).run.input_revision)
        except IdempotencyConflictError as error:
            refused.append(error)

    threads = [threading.Thread(target=submit, args=(content,)) for content in (first, second) * 4]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (len(won), len(refused)) == (4, 4)
    assert len(set(won)) == 1
    assert len(list((store.root / "runs").iterdir())) == 1


def test_old_leftovers_are_swept_and_fresh_ones_are_not(store: LocalStore, bundle: Bundle) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    stale_upload = store.root / "uploads" / bundle.upload(store)
    stale_key = store.root / "keys" / ".0123abcd"
    stale_run = store.root / "runs" / ".0123abcd"
    stale_key.write_text("{")
    stale_run.mkdir()
    long_ago = stale_upload.stat().st_mtime - LEFTOVER_SECONDS - 60
    for path in (stale_upload, stale_key, stale_run):
        os.utime(path, (long_ago, long_ago))
    fresh = store.root / "uploads" / bundle.upload(store)

    assert not stale_upload.exists()
    assert not stale_key.exists()
    assert not stale_run.exists()
    assert fresh.is_dir()
    assert store.run(run.run_id) == run
    assert store.existing("key-1", run.input_revision) == run


def test_a_store_from_before_the_theorem_field_refuses_a_challenge_that_names_a_theorem(
    store: LocalStore, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = json.loads(bundle.files["acceptance.json"])
    challenge = next(item for item in checks["checks"] if item["adapter"] == "lean_challenge")
    challenge["theorem"] = "t"
    bundle.files["acceptance.json"] = json.dumps(checks).encode()
    monkeypatch.setattr(verify, "AcceptanceManifest", OldAcceptanceManifest)
    with pytest.raises(UploadError) as refused:
        store.finalize(bundle.upload(store))
    assert refused.value.problems[0].startswith("acceptance.json: checks.")
    assert refused.value.problems[0].endswith(".theorem: Extra inputs are not permitted")


def test_a_theorem_on_a_check_that_is_not_a_challenge_is_refused_at_upload(
    store: LocalStore, bundle: Bundle
) -> None:
    checks = json.loads(bundle.files["acceptance.json"])
    checks["checks"][0]["theorem"] = "t"
    bundle.files["acceptance.json"] = json.dumps(checks).encode()
    with pytest.raises(UploadError) as refused:
        store.finalize(bundle.upload(store))
    assert "names a theorem but is not a challenge" in refused.value.problems[0]


@pytest.mark.parametrize("adapter", ["document_build", "claim_map"])
def test_a_check_no_adapter_can_run_is_refused_at_upload(
    store: LocalStore, bundle: Bundle, adapter: str
) -> None:
    checks = json.loads(bundle.files["acceptance.json"])
    next(item for item in checks["checks"] if item["id"] == "docs-build")["adapter"] = adapter
    bundle.files["acceptance.json"] = json.dumps(checks).encode()
    with pytest.raises(UploadError) as refused:
        store.finalize(bundle.upload(store))
    assert refused.value.problems == [
        f"check docs-build uses the {adapter} adapter, which nothing can run; use a command check"
    ]

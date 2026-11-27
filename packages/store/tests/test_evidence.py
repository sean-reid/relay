"""One suite over both evidence stores: the scratch directory, and a bucket on the S3 server."""

import json
from collections.abc import Callable
from typing import NamedTuple

import pytest

from relay_store.errors import StoreError
from relay_store.evidence import (
    MAX_EVIDENCE_BYTES,
    EvidenceStore,
    FileEvidence,
    evidence_name,
    upload_missing,
)
from relay_store.evidence_s3 import S3Evidence
from relay_store.local import LocalStore

RUN = "11111111-2222-4333-8444-555555555555"
OTHER = "66666666-7777-4888-8999-aaaaaaaaaaaa"


class Held(NamedTuple):
    store: EvidenceStore
    replace: Callable[[str, str, str, bytes], None]


def attempt(run: str, task: str, number: int, **more: object) -> bytes:
    body = {
        "run_id": run,
        "task_id": task,
        "attempt_id": f"{task}-{number}",
        "ledger_usd": "0.012345",
        "month": "2026-11",
        **more,
    }
    return json.dumps(body).encode()


@pytest.fixture(params=["file", "s3"])
def held(request: pytest.FixtureRequest, store: LocalStore) -> Held:
    if request.param == "file":

        def beside(run: str, task: str, attempt_id: str, data: bytes) -> None:
            directory = store.scratch.run_directory(run) / "evidence" / evidence_name(run)
            (directory / f"{evidence_name(f'{task}-{attempt_id}')}.json").write_bytes(data)

        return Held(FileEvidence(store.scratch), beside)
    remote: S3Evidence = request.getfixturevalue("evidence_s3")

    def put(run: str, task: str, attempt_id: str, data: bytes) -> None:
        key = f"runs/{run}/evidence/{task}/{attempt_id}.json"
        remote.client.put_object(Bucket=remote.bucket, Key=key, Body=data)

    return Held(remote, put)


def test_one_attempt_is_read_back_as_written(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    (found,) = held.store.read_all(RUN)
    assert found.run_id == RUN
    assert found.data == json.loads(attempt(RUN, "api", 1))


def test_a_run_with_several_attempts_reads_all_of_them(held: Held) -> None:
    for task, number in [("api", 1), ("api", 2), ("cli", 1)]:
        held.store.write(RUN, task, f"{task}-{number}", attempt(RUN, task, number))
    found = sorted(item.data["attempt_id"] for item in held.store.read_all(RUN) if item.data)
    assert found == ["api-1", "api-2", "cli-1"]


def test_writing_an_attempt_again_replaces_it(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1, ledger_usd="0.01"))
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1, ledger_usd="0.02"))
    (found,) = held.store.read_all(RUN)
    assert found.data is not None
    assert found.data["ledger_usd"] == "0.02"


def test_reading_one_run_leaves_the_other_runs_out(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    held.store.write(OTHER, "api", "api-1", attempt(OTHER, "api", 1))
    assert [item.run_id for item in held.store.read_all(RUN)] == [RUN]


def test_every_run_is_read_with_the_run_it_belongs_to(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    held.store.write(OTHER, "cli", "cli-1", attempt(OTHER, "cli", 1))
    found = {
        (item.run_id, item.data["attempt_id"]) for item in held.store.read_every() if item.data
    }
    assert found == {(RUN, "api-1"), (OTHER, "cli-1")}


def test_a_store_with_nothing_in_it_reads_nothing(held: Held) -> None:
    assert list(held.store.read_all(RUN)) == []
    assert list(held.store.read_every()) == []
    assert held.store.held(RUN) == frozenset()


def test_held_names_the_attempts_a_run_has(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    held.store.write(RUN, "cli", "cli-2", attempt(RUN, "cli", 2))
    assert held.store.held(RUN) == {("api", "api-1"), ("cli", "cli-2")}


def test_evidence_over_the_size_cap_is_refused_on_write(held: Held) -> None:
    padding = "x" * MAX_EVIDENCE_BYTES
    with pytest.raises(StoreError, match="limit"):
        held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1, log=padding))
    assert list(held.store.read_every()) == []


@pytest.mark.parametrize(
    "damage",
    [b"not json at all", b"[1, 2]", b'{"run_id": "' + b"x" * MAX_EVIDENCE_BYTES + b'"}'],
    ids=["text", "list", "oversize"],
)
def test_an_object_replaced_by_one_that_cannot_be_used_is_reported_unusable(
    held: Held, damage: bytes
) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    held.store.write(RUN, "cli", "cli-1", attempt(RUN, "cli", 1))
    held.replace(RUN, "api", "api-1", damage)
    for found in (list(held.store.read_all(RUN)), list(held.store.read_every())):
        assert [item.data["attempt_id"] for item in found if item.data] == ["cli-1"]
        assert len(found) == 2


@pytest.mark.parametrize(
    ("run", "task", "attempt_id"),
    [
        ("../escape", "api", "api-1"),
        ("short", "api", "api-1"),
        (RUN, "../api", "api-1"),
        (RUN, "Api", "api-1"),
        (RUN, "api", "api/1"),
        (RUN, "api", "api-one"),
        (RUN, "api", "api-1\n"),
        (RUN, "", "-1"),
    ],
)
def test_an_id_that_is_not_a_valid_shape_is_refused_on_write(
    held: Held, run: str, task: str, attempt_id: str
) -> None:
    with pytest.raises(StoreError, match="is not a"):
        held.store.write(run, task, attempt_id, b"{}")
    assert list(held.store.read_every()) == []


def test_an_object_that_names_other_ids_than_its_key_is_reported_unusable(
    evidence_s3: S3Evidence,
) -> None:
    evidence_s3.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    evidence_s3.client.put_object(
        Bucket=evidence_s3.bucket,
        Key=f"runs/{RUN}/evidence/api/api-2.json",
        Body=attempt(OTHER, "api", 2),
    )
    found = {item.where.rsplit("/", 1)[1]: item.data for item in evidence_s3.read_all(RUN)}
    assert found["api-2.json"] is None
    assert found["api-1.json"] is not None


def test_a_bucket_that_cannot_be_listed_is_reported_unusable(evidence_s3: S3Evidence) -> None:
    gone = S3Evidence("relay-no-such-bucket", evidence_s3.client)
    (found,) = gone.read_every()
    assert found.data is None
    with pytest.raises(StoreError):
        gone.held(RUN)


def test_a_run_id_that_is_not_a_valid_shape_is_refused_on_read(evidence_s3: S3Evidence) -> None:
    with pytest.raises(StoreError, match="is not a run id"):
        list(evidence_s3.read_all("../x"))
    with pytest.raises(StoreError, match="is not a run id"):
        evidence_s3.held("../x")


def test_local_evidence_the_store_lacks_is_uploaded_once(
    evidence_s3: S3Evidence, store: LocalStore
) -> None:
    local = FileEvidence(store.scratch)
    local.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    local.write(OTHER, "cli", "cli-1", attempt(OTHER, "cli", 1))
    evidence_s3.write(RUN, "api", "api-1", attempt(RUN, "api", 1, ledger_usd="0.5"))

    assert upload_missing(local, evidence_s3) == []

    found = {item.data["attempt_id"]: item.data for item in evidence_s3.read_every() if item.data}
    assert set(found) == {"api-1", "cli-1"}
    assert found["api-1"]["ledger_usd"] == "0.5"
    assert upload_missing(local, evidence_s3) == []
    assert len(list(evidence_s3.read_every())) == 2


def test_local_evidence_that_cannot_be_uploaded_is_named(
    evidence_s3: S3Evidence, store: LocalStore
) -> None:
    local = FileEvidence(store.scratch)
    local.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    torn = store.scratch.run_directory(OTHER) / "evidence" / "ab"
    torn.mkdir(parents=True)
    (torn / "torn.json").write_text("{")
    gone = S3Evidence("relay-no-such-bucket", evidence_s3.client)

    behind = upload_missing(local, gone)

    assert len(behind) == 2
    assert any(name.endswith("torn.json") for name in behind)


def test_a_file_store_has_nothing_to_upload(store: LocalStore) -> None:
    local = FileEvidence(store.scratch)
    local.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    assert upload_missing(local, FileEvidence(store.scratch)) == []

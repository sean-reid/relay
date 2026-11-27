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
)
from relay_store.evidence_s3 import S3Evidence
from relay_store.local import LocalStore

RUN = "11111111-2222-4333-8444-555555555555"
OTHER = "66666666-7777-4888-8999-aaaaaaaaaaaa"


class Held(NamedTuple):
    store: EvidenceStore
    replace: Callable[[str, str, str, bytes], None]
    remove: Callable[[str, str, str], None]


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

        def unlink(run: str, task: str, attempt_id: str) -> None:
            directory = store.scratch.run_directory(run) / "evidence" / evidence_name(run)
            (directory / f"{evidence_name(f'{task}-{attempt_id}')}.json").unlink()

        return Held(FileEvidence(store.scratch), beside, unlink)
    remote: S3Evidence = request.getfixturevalue("evidence_s3")

    def put(run: str, task: str, attempt_id: str, data: bytes) -> None:
        key = f"runs/{run}/evidence/{task}/{attempt_id}.json"
        remote.client.put_object(Bucket=remote.bucket, Key=key, Body=data)

    def delete(run: str, task: str, attempt_id: str) -> None:
        key = f"runs/{run}/evidence/{task}/{attempt_id}.json"
        remote.client.delete_object(Bucket=remote.bucket, Key=key)

    return Held(remote, put, delete)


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


def test_a_missing_attempt_reads_as_none(held: Held) -> None:
    assert held.store.read_one(RUN, "api", "api-1") is None


def test_one_attempt_is_read_with_a_version_that_changes_when_it_does(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1, ledger_usd="0.01"))
    first = held.store.read_one(RUN, "api", "api-1")
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1, ledger_usd="0.02"))
    second = held.store.read_one(RUN, "api", "api-1")
    assert first is not None
    assert second is not None
    assert first.body == attempt(RUN, "api", 1, ledger_usd="0.01")
    assert second.body == attempt(RUN, "api", 1, ledger_usd="0.02")
    assert first.version != second.version


def test_a_first_write_that_finds_the_attempt_already_kept_loses(held: Held) -> None:
    assert held.store.replace(RUN, "api", "api-1", attempt(RUN, "api", 1, month="a"), None)
    assert not held.store.replace(RUN, "api", "api-1", attempt(RUN, "api", 1, month="b"), None)
    stored = held.store.read_one(RUN, "api", "api-1")
    assert stored is not None
    assert stored.body == attempt(RUN, "api", 1, month="a")


def test_a_replacement_wins_only_against_the_object_it_read(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1, month="a"))
    read = held.store.read_one(RUN, "api", "api-1")
    assert read is not None
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1, month="b"))

    assert not held.store.replace(
        RUN, "api", "api-1", attempt(RUN, "api", 1, month="c"), read.version
    )

    current = held.store.read_one(RUN, "api", "api-1")
    assert current is not None
    assert held.store.replace(
        RUN, "api", "api-1", attempt(RUN, "api", 1, month="c"), current.version
    )
    final = held.store.read_one(RUN, "api", "api-1")
    assert final is not None
    assert final.body == attempt(RUN, "api", 1, month="c")


def test_a_damaged_object_is_read_with_no_body_and_can_be_replaced(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    held.replace(RUN, "api", "api-1", b"x" * (MAX_EVIDENCE_BYTES + 1))
    stored = held.store.read_one(RUN, "api", "api-1")
    assert stored is not None
    assert stored.body is None
    assert held.store.replace(RUN, "api", "api-1", attempt(RUN, "api", 1), stored.version)
    healed = held.store.read_one(RUN, "api", "api-1")
    assert healed is not None
    assert healed.body == attempt(RUN, "api", 1)


def test_a_run_id_too_long_for_an_object_key_is_refused_before_any_call(held: Held) -> None:
    long = "a" * 1000
    with pytest.raises(StoreError, match="too long"):
        held.store.write(long, "api", "api-1", b"{}")
    with pytest.raises(StoreError, match="too long"):
        list(held.store.read_all(long))


def test_a_replacement_loses_when_the_object_was_deleted_in_between(held: Held) -> None:
    held.store.write(RUN, "api", "api-1", attempt(RUN, "api", 1))
    read = held.store.read_one(RUN, "api", "api-1")
    assert read is not None
    held.remove(RUN, "api", "api-1")

    assert not held.store.replace(
        RUN, "api", "api-1", attempt(RUN, "api", 1, month="b"), read.version
    )
    assert held.store.read_one(RUN, "api", "api-1") is None


def test_a_provisional_written_late_does_not_land_over_the_final(held: Held) -> None:
    final = attempt(RUN, "api", 1, detail="")
    held.store.write(RUN, "api", "api-1", final)

    assert not held.store.replace(
        RUN, "api", "api-1", attempt(RUN, "api", 1, detail="provisional"), None, within=2.0
    )

    stored = held.store.read_one(RUN, "api", "api-1")
    assert stored is not None
    assert stored.body == final


def test_a_provisional_is_kept_when_the_attempt_has_nothing_yet(held: Held) -> None:
    provisional = attempt(RUN, "api", 1, detail="provisional")
    assert held.store.replace(RUN, "api", "api-1", provisional, None, within=2.0)
    final = attempt(RUN, "api", 1, detail="")
    held.store.write(RUN, "api", "api-1", final)
    stored = held.store.read_one(RUN, "api", "api-1")
    assert stored is not None
    assert stored.body == final

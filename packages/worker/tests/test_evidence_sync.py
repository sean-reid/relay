"""Copying local evidence into a bucket on RustFS, and counting what it leaves behind."""

import io
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from botocore.awsrequest import AWSResponse

import s3_server
from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence
from relay_store.evidence_s3 import S3Evidence
from relay_store.local import LocalStore
from relay_worker.evidence_sync import Behind, upload_missing
from relay_worker.models import Evidence
from relay_worker.spend import DamagedEvidenceError, prior_spend

RUN = "11111111-2222-4333-8444-555555555555"
OTHER = "66666666-7777-4888-8999-aaaaaaaaaaaa"
MONTH = "2026-11"


def record(run: str, *, final: bool, nanos: int = 100, number: int = 1, note: str = "") -> bytes:
    item = Evidence(
        run_id=run,
        task_id="api",
        attempt_id=f"api-{number}",
        number=number,
        model="claude-sonnet-5-5",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        outcome="candidate" if final else "crashed",
        month=MONTH,
        detail=note if final else PROVISIONAL_DETAIL,
        ledger_nanos=nanos if final else 0,
        held_nanos=0 if final else nanos,
    )
    return (json.dumps(item.model_dump(mode="json"), indent=2) + "\n").encode()


@pytest.fixture
def local(store: LocalStore) -> FileEvidence:
    return FileEvidence(store.scratch)


def kept(remote: S3Evidence, run: str = RUN, attempt: str = "api-1") -> bytes | None:
    stored = remote.read_one(run, "api", attempt)
    return None if stored is None else stored.body


def test_a_file_the_bucket_lacks_is_uploaded_with_its_own_bytes(
    local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    raw = record(RUN, final=True)
    local.write(RUN, "api", "api-1", raw)
    behind = upload_missing(local, evidence_s3)
    assert (behind.unusable, behind.unsent) == ([], [])
    assert kept(evidence_s3) == raw


def test_a_final_file_replaces_a_provisional_object(
    local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    evidence_s3.write(RUN, "api", "api-1", record(RUN, final=False, nanos=900))
    final = record(RUN, final=True, nanos=40)
    local.write(RUN, "api", "api-1", final)
    behind = upload_missing(local, evidence_s3)
    assert (behind.unusable, behind.unsent) == ([], [])
    assert kept(evidence_s3) == final


def test_a_provisional_file_never_replaces_a_final_object(
    local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    final = record(RUN, final=True, nanos=40)
    evidence_s3.write(RUN, "api", "api-1", final)
    local.write(RUN, "api", "api-1", record(RUN, final=False, nanos=900))
    behind = upload_missing(local, evidence_s3)
    assert (behind.unusable, behind.unsent) == ([], [])
    assert kept(evidence_s3) == final


def test_a_damaged_object_is_replaced_by_the_file(
    local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    evidence_s3.client.put_object(
        Bucket=evidence_s3.bucket, Key=f"runs/{RUN}/evidence/api/api-1.json", Body=b"{torn"
    )
    final = record(RUN, final=True)
    local.write(RUN, "api", "api-1", final)
    behind = upload_missing(local, evidence_s3)
    assert (behind.unusable, behind.unsent) == ([], [])
    assert kept(evidence_s3) == final


def test_two_different_final_records_are_reported_and_neither_is_picked(
    local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    theirs = record(RUN, final=True, nanos=10)
    evidence_s3.write(RUN, "api", "api-1", theirs)
    local.write(RUN, "api", "api-1", record(RUN, final=True, nanos=20))
    behind = upload_missing(local, evidence_s3)
    assert len(behind.unusable) == 1
    assert behind.unsent == []
    assert kept(evidence_s3) == theirs


def test_identical_final_records_leave_the_object_untouched(
    local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    raw = record(RUN, final=True)
    evidence_s3.write(RUN, "api", "api-1", raw)
    local.write(RUN, "api", "api-1", raw)
    before = evidence_s3.read_one(RUN, "api", "api-1")
    assert upload_missing(local, evidence_s3) == ([], [])
    assert evidence_s3.read_one(RUN, "api", "api-1") == before


def test_a_file_that_names_another_run_than_its_directory_is_unusable(
    local: FileEvidence, evidence_s3: S3Evidence, store: LocalStore
) -> None:
    directory = store.scratch.run_directory(RUN) / "evidence" / "ab"
    directory.mkdir(parents=True)
    (directory / "a.json").write_bytes(record(OTHER, final=True))
    behind = upload_missing(local, evidence_s3)
    assert len(behind.unusable) == 1
    assert list(evidence_s3.read_every()) == []


def test_two_machines_uploading_different_final_records_leave_exactly_one(
    evidence_s3: S3Evidence, tmp_path: Path
) -> None:
    first, second = (FileEvidence(LocalStore(tmp_path / name).scratch) for name in ("a", "b"))
    first.write(RUN, "api", "api-1", record(RUN, final=True, nanos=10))
    second.write(RUN, "api", "api-1", record(RUN, final=True, nanos=20))
    gate = threading.Barrier(2)
    results: list[Behind] = []

    def go(local: FileEvidence) -> None:
        gate.wait()
        results.append(upload_missing(local, evidence_s3))

    threads = [threading.Thread(target=go, args=(local,)) for local in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(len(behind.unusable) for behind in results) == [0, 1]
    stored = kept(evidence_s3)
    assert stored in (record(RUN, final=True, nanos=10), record(RUN, final=True, nanos=20))


def test_an_upload_that_fails_leaves_the_readable_file_unsent_and_a_torn_one_unusable(
    local: FileEvidence, evidence_s3: S3Evidence, store: LocalStore
) -> None:
    local.write(RUN, "api", "api-1", record(RUN, final=True))
    torn = store.scratch.run_directory(OTHER) / "evidence" / "ab"
    torn.mkdir(parents=True)
    (torn / "torn.json").write_text("{")
    gone = S3Evidence("relay-no-such-bucket", evidence_s3.client)

    behind = upload_missing(local, gone)

    assert [found.run_id for found in behind.unsent] == [RUN]
    assert len(behind.unusable) == 1
    assert behind.unusable[0].endswith("torn.json")


def test_a_file_store_has_nothing_to_upload(local: FileEvidence, store: LocalStore) -> None:
    local.write(RUN, "api", "api-1", record(RUN, final=True))
    assert upload_missing(local, FileEvidence(store.scratch)) == ([], [])


def test_unsent_evidence_refuses_the_run_unless_damage_is_ignored_and_is_then_counted_once(
    local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    evidence_s3.write(RUN, "api", "api-1", record(RUN, final=False, nanos=900))
    local.write(RUN, "api", "api-1", record(RUN, final=True, nanos=40))
    behind = upload_missing(local, S3Evidence("relay-no-such-bucket", evidence_s3.client))
    warnings: list[str] = []

    with pytest.raises(DamagedEvidenceError, match=r"api-api-1-\w+\.json"):
        prior_spend(evidence_s3, RUN, ["api"], MONTH, warnings.append, False, behind)

    spend = prior_spend(evidence_s3, RUN, ["api"], MONTH, warnings.append, True, behind)
    assert spend.month_nanos == spend.run_nanos == 40
    assert any("readable but was not uploaded" in warning for warning in warnings)


def test_a_sync_that_runs_out_of_time_reports_every_file_it_did_not_reach(
    local: FileEvidence,
) -> None:
    for number in range(1, 6):
        local.write(RUN, "api", f"api-{number}", record(RUN, final=True, number=number))
    nowhere = S3Evidence("bucket", s3_server.client_for("http://127.0.0.1:1"))
    started = time.monotonic()

    behind = upload_missing(local, nowhere, seconds=0.3)

    assert len(behind.unsent) == 5
    assert behind.unusable == []
    assert time.monotonic() - started < 5


def test_a_held_out_paths_log_in_the_evidence_directory_is_ignored_by_a_file_store(
    store: LocalStore, local: FileEvidence
) -> None:
    local.write(RUN, "api", "api-1", record(RUN, final=True, nanos=70))
    directory = store.scratch.run_directory(RUN) / "evidence"
    (directory / "held-out-paths.log").write_text("checks/hidden.sh is held out by check unit\n")
    (directory / "tasks" / "api").mkdir(parents=True)
    (directory / "tasks" / "api" / "held-out-paths.log").write_text("x\n")
    warnings: list[str] = []
    behind = upload_missing(local, local)
    spend = prior_spend(local, RUN, ["api"], MONTH, warnings.append, False, behind)
    assert (behind.unusable, behind.unsent) == ([], [])
    assert spend.month_nanos == spend.run_nanos == 70
    assert warnings == []


def test_a_held_out_paths_log_in_the_evidence_directory_is_not_synced_or_reported(
    store: LocalStore, local: FileEvidence, evidence_s3: S3Evidence
) -> None:
    local.write(RUN, "api", "api-1", record(RUN, final=True, nanos=70))
    directory = store.scratch.run_directory(RUN) / "evidence"
    (directory / "held-out-paths.log").write_text("checks/hidden.sh is held out by check unit\n")
    warnings: list[str] = []
    behind = upload_missing(local, evidence_s3)
    spend = prior_spend(evidence_s3, RUN, ["api"], MONTH, warnings.append, False, behind)
    assert (behind.unusable, behind.unsent) == ([], [])
    assert spend.month_nanos == spend.run_nanos == 70
    assert warnings == []
    assert evidence_s3.read_one(RUN, "api", "api-1") is not None


def _task_record(number: int) -> bytes:
    task = f"task-{number:02d}"
    item = Evidence(
        run_id=RUN,
        task_id=task,
        attempt_id=f"{task}-1",
        number=1,
        model="claude-sonnet-5-5",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        outcome="candidate",
        month=MONTH,
        ledger_nanos=100,
    )
    return json.dumps(item.model_dump(mode="json")).encode()


def _fill(remote: S3Evidence, count: int) -> None:
    for number in range(1, count + 1):
        remote.write(RUN, f"task-{number:02d}", f"task-{number:02d}-1", _task_record(number))


def test_the_month_limit_fails_closed_on_a_damaged_object_among_parallel_reads(
    evidence_s3: S3Evidence,
) -> None:
    _fill(evidence_s3, 40)
    evidence_s3.write(RUN, "task-20", "task-20-2", b"{broken")
    warnings: list[str] = []

    with pytest.raises(DamagedEvidenceError, match=r"task-20-2\.json"):
        prior_spend(evidence_s3, RUN, ["task-01"], MONTH, warnings.append)

    spend = prior_spend(evidence_s3, RUN, ["task-01"], MONTH, warnings.append, True)
    assert spend.month_nanos == 40 * 100
    assert sum("task-20-2.json" in warning for warning in warnings) == 1


def test_the_month_limit_fails_closed_on_an_object_that_cannot_be_read_among_parallel_reads(
    evidence_s3: S3Evidence,
) -> None:
    _fill(evidence_s3, 40)

    def refuse(request: Any, **_: Any) -> AWSResponse | None:
        if request.url.split("?")[0].endswith("task-33/task-33-1.json"):
            headers: Any = {"Content-Length": "0"}
            return AWSResponse("http://bucket", 500, headers, io.BytesIO(b""))
        return None

    evidence_s3.client.meta.events.register("before-send.s3.GetObject", refuse)  # type: ignore[arg-type]

    with pytest.raises(DamagedEvidenceError, match=r"task-33-1\.json"):
        prior_spend(evidence_s3, RUN, ["task-01"], MONTH, lambda text: None)

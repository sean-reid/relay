"""An attempt's request journal beside its evidence file, written through the real gateway."""

import json
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from journal_support import MONTH, Act, Journaled, ask, count
from journal_support import journaled as journaled
from scripted import ScriptedSandbox, writes

from relay_controller.worker import Assignment
from relay_domain.manifest import RunManifest
from relay_gateway.admission import AttemptBinding
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import settled_nanos
from relay_gateway.fake_provider import USAGE, FakeUpstream
from relay_gateway.journal import fold
from relay_gateway.serve import Limits, Serving, serving
from relay_gateway.usage import normalize
from relay_store.evidence import FileEvidence
from relay_worker import SdkWorker, request_journal
from relay_worker.request_journal import SUFFIX, AttemptJournals

EACH = settled_nanos(normalize(USAGE), load_catalog().price("claude-sonnet-5-5"))
PROMPT = "the launch code is tango-77"


def two_requests(post: Callable[[str, str], Any]) -> Act:
    def act(token: str, tree: Path, out: Path) -> int | None:
        for text in (PROMPT, "and the second"):
            assert post(token, text).status_code == 200
        return writes()(tree, out)

    return act


def test_the_journal_opens_before_the_provisional_file_and_the_credential(
    journaled: Journaled,
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence, journal = journaled.attempt_files(assignment)
    seen: dict[str, bool] = {}
    open_journal, issue = AttemptJournals.open, Serving.issue

    def opening(self: AttemptJournals, *args: Any) -> Path:
        seen["evidence before the journal"] = evidence.exists()
        return open_journal(self, *args)

    def issuing(self: Serving, *args: Any) -> str:
        seen["evidence at the credential"] = evidence.exists()
        seen["journal at the credential"] = journal.is_file()
        return issue(self, *args)

    monkeypatch.setattr(AttemptJournals, "open", opening)
    monkeypatch.setattr(Serving, "issue", issuing)
    worker, _ = journaled.worker(lambda token, tree, out: writes()(tree, out), manifest, commit)
    worker.work(assignment)
    assert seen == {
        "evidence before the journal": False,
        "evidence at the credential": True,
        "journal at the credential": True,
    }
    assert fold(journal.read_bytes().splitlines(keepends=True)) is not None


def test_a_requests_lines_hold_its_id_and_nanos_and_fold_to_the_evidence(
    journaled: Journaled,
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
) -> None:
    worker, sandbox = journaled.worker(two_requests(journaled.post), manifest, commit)
    worker.work(assignment)
    evidence_file, journal = journaled.attempt_files(assignment)
    raw = journal.read_bytes()
    token = sandbox.calls[0]["env"]["RELAY_ATTEMPT_TOKEN"]
    for secret in (PROMPT, "and the second", token, "sk-ant", "Bearer", "authorization", "ok"):
        assert secret.encode() not in raw
    entries = [json.loads(line) for line in raw.splitlines()]
    assert [entry["event"] for entry in entries] == ["open", "sent", "settled", "sent", "settled"]
    assert set(entries[0]) == {"event", "scope", "limit"}
    assert all(set(entry) <= {"event", "request", "reserved", "nanos"} for entry in entries[1:])
    assert entries[0]["scope"] == f"attempt:run-0001/{assignment.task.id}/{assignment.attempt_id}"

    folded = fold(raw.splitlines(keepends=True))
    assert folded is not None
    assert (folded.settled_nanos, folded.held_nanos, folded.requests) == (2 * EACH, 0, 2)
    final = json.loads(evidence_file.read_text())
    assert (final["ledger_nanos"], final["held_nanos"], final["requests"]) == (2 * EACH, 0, 2)
    assert final["outcome"] == "candidate"


def test_the_sent_line_is_synced_to_stable_storage_and_the_others_are_not(
    journaled: Journaled,
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, journal = journaled.attempt_files(assignment)
    synced: list[list[str]] = []

    def record(descriptor: int) -> None:
        synced.append([json.loads(line)["event"] for line in journal.read_bytes().splitlines()])

    monkeypatch.setattr(request_journal, "full_sync", record)
    worker, _ = journaled.worker(two_requests(journaled.post), manifest, commit)
    worker.work(assignment)
    assert synced == [["open"], ["open", "sent"], ["open", "sent", "settled", "sent"]]


def test_a_journal_that_exists_refuses_a_second_open_of_the_attempt(
    journaled: Journaled,
) -> None:
    path = journaled.journals.path("run-0001", "api", "api-1")
    path.parent.mkdir(parents=True)
    journaled.journals.open("run-0001", "api", "api-1", 10)
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        journaled.journals.open("run-0001", "api", "api-1", 99)
    assert path.read_bytes() == before


def test_a_line_for_an_attempt_that_was_never_opened_is_refused(journaled: Journaled) -> None:
    with pytest.raises(FileNotFoundError):
        journaled.journals.append("attempt:run-0001/api/api-9", {"event": "sent"})


def test_the_evidence_walk_ignores_the_journal(
    journaled: Journaled,
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
) -> None:
    worker, _ = journaled.worker(two_requests(journaled.post), manifest, commit)
    worker.work(assignment)
    evidence_file, journal = journaled.attempt_files(assignment)
    journal.with_name("loose" + SUFFIX).write_bytes(b"not json at all\n")
    files = FileEvidence(journaled.scratch)
    assert [Path(where) for _, where, _ in files.read_files()] == [evidence_file]
    assert [Path(found.where) for found in files.read_every()] == [evidence_file]
    assert [Path(found.where) for found in files.read_all("run-0001")] == [evidence_file]
    assert all(found.data is not None for found in files.read_every())


def test_a_gateway_with_no_journal_leaves_no_journal_file(
    tmp_path: Path,
    upstream: tuple[FakeUpstream, str],
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    with serving(api_base=upstream[1], count_tokens=count) as handle:
        sandbox = ScriptedSandbox(writes())
        SdkWorker(
            sandbox,
            handle,
            commit,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=Decimal("50"),
            evidence_dir=tmp_path / "evidence",
            month=MONTH,
        ).work(assignment)
    assert list((tmp_path / "evidence").rglob("*.json"))
    assert list((tmp_path / "evidence").rglob("*.jsonl")) == []


def test_a_request_of_an_attempt_with_no_journal_is_stopped_before_the_provider(
    journaled: Journaled, assignment: Assignment
) -> None:
    binding = AttemptBinding(
        run_id=assignment.run_id,
        task_id=assignment.task.id,
        attempt_id=assignment.attempt_id,
        month=MONTH,
        model="claude-sonnet-5-5",
        max_output_tokens=1000,
    )
    limits = Limits(attempt=10**9, task=10**9, run=10**9, month=10**9)
    token = journaled.handle.issue(binding, limits, timedelta(minutes=5))
    assert ask(journaled.handle.base_url, token).status_code >= 500
    assert journaled.fake.sent() == []
    assert journaled.handle.spent(binding).held == 0
    assert journaled.handle.spent(binding).nanos == 0


def test_a_partial_write_is_cut_back_so_the_next_line_stands_alone(
    journaled: Journaled, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = journaled.journals.path("run-0001", "api", "api-1")
    path.parent.mkdir(parents=True)
    journaled.journals.open("run-0001", "api", "api-1", 10)
    scope = "attempt:run-0001/api/api-1"
    real = request_journal._write

    def torn(descriptor: int, line: bytes) -> None:
        real(descriptor, line[:7])
        raise OSError("no space left on device")

    monkeypatch.setattr(request_journal, "_write", torn)
    with pytest.raises(OSError, match="no space"):
        journaled.journals.append(scope, {"event": "sent", "request": "q1", "reserved": 5})
    monkeypatch.undo()
    journaled.journals.append(scope, {"event": "sent", "request": "q2", "reserved": 6})
    folded = fold(path.read_bytes().splitlines(keepends=True))
    assert folded is not None
    assert (folded.requests, folded.held_nanos) == (1, 6)


def test_a_sync_that_fails_after_a_complete_write_leaves_the_file_as_it_was(
    journaled: Journaled, assignment: Assignment, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, task, attempt = assignment.run_id, assignment.task.id, assignment.attempt_id
    path = journaled.journals.path(run, task, attempt)
    path.parent.mkdir(parents=True)
    journaled.journals.open(run, task, attempt, 10**9)
    before = path.read_bytes()

    def refuse(descriptor: int) -> None:
        raise OSError("the drive went away")

    monkeypatch.setattr(request_journal, "full_sync", refuse)
    binding = AttemptBinding(
        run_id=run, task_id=task, attempt_id=attempt, month=MONTH,
        model="claude-sonnet-5-5", max_output_tokens=1000,
    )  # fmt: skip
    limits = Limits(attempt=10**9, task=10**9, run=10**9, month=10**9)
    token = journaled.handle.issue(binding, limits, timedelta(minutes=5))
    assert ask(journaled.handle.base_url, token).status_code >= 500
    assert path.read_bytes() == before
    assert journaled.fake.sent() == []
    assert journaled.handle.spent(binding).held == 0
    folded = fold(path.read_bytes().splitlines(keepends=True))
    assert folded is not None
    assert (folded.requests, folded.held_nanos) == (0, 0)


def test_a_failed_append_never_cuts_another_writers_line(
    journaled: Journaled, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    path = journaled.journals.path("run-0001", "api", "api-1")
    path.parent.mkdir(parents=True)
    journaled.journals.open("run-0001", "api", "api-1", 10)
    scope = "attempt:run-0001/api/api-1"
    real = request_journal.full_sync

    def flaky(descriptor: int) -> None:
        real(descriptor)
        if b'"bad' in path.read_bytes().splitlines(keepends=True)[-1]:
            raise OSError("sync failed")

    monkeypatch.setattr(request_journal, "full_sync", flaky)
    failures: list[int] = []

    def bad() -> None:
        for n in range(40):
            try:
                journaled.journals.append(
                    scope, {"event": "sent", "request": f"bad{n}", "reserved": 1}, durable=True
                )
            except OSError:
                failures.append(n)

    def good() -> None:
        for n in range(40):
            journaled.journals.append(
                scope, {"event": "sent", "request": f"good{n}", "reserved": 2}, durable=True
            )

    threads = [threading.Thread(target=bad), threading.Thread(target=good)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(failures) == 40
    folded = fold(path.read_bytes().splitlines(keepends=True))
    assert folded is not None
    assert (folded.requests, folded.held_nanos) == (40, 80)
    assert b'"bad' not in path.read_bytes()

"""The evidence file never understates what an attempt may have spent, whatever stops it."""

import json
import os
import signal
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from scripted import Behavior, ScriptedSandbox, evidence_path, writes

from relay_controller import sandbox_usage
from relay_controller.sandbox_cpu import CGROUP_PARENT
from relay_controller.sandbox_usage import Usage
from relay_controller.worker import Assignment
from relay_domain.evidence import Evidence
from relay_domain.money import to_nanos
from relay_gateway.admission import AttemptBinding
from relay_gateway.serve import Serving, Spent
from relay_worker import SdkWorker, request_journal
from relay_worker.sdk_worker import _signals_held

Make = Callable[..., SdkWorker]


def limit_of(assignment: Assignment) -> int:
    return to_nanos(assignment.task.model_budget_usd)


def stored(tmp_path: Path, assignment: Assignment) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(evidence_path(tmp_path, assignment, ".json").read_text())
    return found


def interrupted(tree: Path, out: Path) -> int | None:
    raise KeyboardInterrupt


def test_a_provisional_file_stands_before_the_agent_runs_and_is_replaced_whole(
    make_worker: Make, assignment: Assignment, tmp_path: Path
) -> None:
    seen: list[dict[str, Any]] = []
    run = writes()

    def look(tree: Path, out: Path) -> int | None:
        seen.append(stored(tmp_path, assignment))
        return run(tree, out)

    make_worker(ScriptedSandbox(look)).work(assignment)

    (before,) = seen
    assert before["outcome"] == "crashed"
    assert before["month"] == "2026-11"
    assert (before["ledger_nanos"], before["held_nanos"]) == (0, limit_of(assignment))
    assert before["drained"] is False
    after = stored(tmp_path, assignment)
    assert after["outcome"] == "candidate"
    assert after["held_nanos"] == 0
    assert after["detail"] == ""
    assert list(evidence_path(tmp_path, assignment, ".json").parent.glob("*.tmp")) == []


def test_a_write_that_fails_leaves_the_earlier_file_standing(
    make_worker: Make, assignment: Assignment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replace, calls = os.replace, []

    def torn(source: Any, target: Any) -> None:
        calls.append(source)
        if len(calls) > 1:
            raise OSError("the disk went away")
        replace(source, target)

    monkeypatch.setattr("relay_worker.sdk_worker.os.replace", torn)
    make_worker(ScriptedSandbox(writes())).work(assignment)
    kept = stored(tmp_path, assignment)
    assert (kept["outcome"], kept["ledger_nanos"], kept["held_nanos"]) == (
        "crashed",
        0,
        limit_of(assignment),
    )
    assert list(evidence_path(tmp_path, assignment, ".json").parent.glob("*.tmp")) == []


def test_a_provisional_file_that_cannot_be_written_stops_the_attempt_before_any_credential(
    make_worker: Make, assignment: Assignment, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued: list[AttemptBinding] = []
    monkeypatch.setattr(Serving, "issue", lambda self, binding, *a, **k: issued.append(binding))

    def refuse(source: Any, target: Any) -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr("relay_worker.sdk_worker.os.replace", refuse)
    sandbox = ScriptedSandbox(writes())
    with pytest.raises(OSError, match="read-only"):
        make_worker(sandbox).work(assignment)
    assert issued == []
    assert sandbox.calls == []


def test_a_credential_that_will_not_revoke_keeps_the_upper_bound(
    make_worker: Make, assignment: Assignment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Serving, binding: AttemptBinding) -> None:
        raise RuntimeError("the gateway is gone")

    monkeypatch.setattr(Serving, "revoke", refuse)
    with pytest.raises(RuntimeError, match="the gateway is gone"):
        make_worker(ScriptedSandbox(writes())).work(assignment)
    kept = stored(tmp_path, assignment)
    assert (kept["ledger_nanos"], kept["held_nanos"]) == (0, limit_of(assignment))
    assert "was not revoked" in kept["detail"]


@pytest.mark.parametrize("behavior", [writes(), interrupted], ids=["normal", "interrupt"])
def test_books_that_cannot_be_read_keep_the_upper_bound(
    behavior: Behavior,
    make_worker: Make,
    assignment: Assignment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(self: Serving, binding: AttemptBinding) -> Spent:
        raise RuntimeError("the ledger is unreachable")

    monkeypatch.setattr(Serving, "spent", refuse)
    worker = make_worker(ScriptedSandbox(behavior))
    if behavior is interrupted:
        with pytest.raises(KeyboardInterrupt):
            worker.work(assignment)
    else:
        worker.work(assignment)
    kept = stored(tmp_path, assignment)
    assert (kept["ledger_nanos"], kept["held_nanos"]) == (0, limit_of(assignment))
    assert kept["outcome"] == ("interrupted" if behavior is interrupted else "candidate")


def test_a_drain_that_did_not_finish_records_what_the_ledger_still_holds(
    make_worker: Make, assignment: Assignment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def open_request(self: Serving, binding: AttemptBinding) -> Spent:
        return Spent(
            nanos=5, held=7, requests=2, refused=0, unresolved=1, input_tokens=3, output_tokens=4
        )

    monkeypatch.setattr(Serving, "drain", lambda self, binding, timeout=15: False)
    monkeypatch.setattr(Serving, "spent", open_request)
    make_worker(ScriptedSandbox(writes())).work(assignment)
    kept = stored(tmp_path, assignment)
    assert (kept["drained"], kept["ledger_nanos"], kept["held_nanos"]) == (False, 5, 7)


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_a_second_signal_during_the_cleanup_does_not_skip_the_record(
    name: str,
    make_worker: Make,
    assignment: Assignment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    number = getattr(signal, name)

    def raise_interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    drain = Serving.drain
    sent: list[int] = []

    def signalled(self: Serving, binding: AttemptBinding, timeout: float = 15) -> bool:
        sent.append(number)
        os.kill(os.getpid(), number)
        return drain(self, binding, timeout)

    before = signal.signal(number, raise_interrupt)
    try:
        monkeypatch.setattr(Serving, "drain", signalled)
        with pytest.raises(KeyboardInterrupt):
            make_worker(ScriptedSandbox(interrupted)).work(assignment)
        assert signal.getsignal(number) is raise_interrupt
    finally:
        signal.signal(number, before)
    assert sent == [number]
    kept = stored(tmp_path, assignment)
    assert kept["outcome"] == "interrupted"
    assert kept["drained"] is True
    assert kept["held_nanos"] == 0


def test_handlers_are_left_alone_off_the_main_thread() -> None:
    inside: list[Any] = []

    def probe() -> None:
        with _signals_held(redeliver=True):
            inside.append(signal.getsignal(signal.SIGINT))

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    assert inside == [signal.getsignal(signal.SIGINT)]


def test_a_signal_during_the_settle_still_writes_the_real_figures_then_interrupts(
    make_worker: Make, assignment: Assignment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drain = Serving.drain

    def signalled(self: Serving, binding: AttemptBinding, timeout: float = 15) -> bool:
        os.kill(os.getpid(), signal.SIGINT)
        return drain(self, binding, timeout)

    before = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(Serving, "drain", signalled)
    with pytest.raises(KeyboardInterrupt):
        make_worker(ScriptedSandbox(writes())).work(assignment)
    assert signal.getsignal(signal.SIGINT) is before
    kept = stored(tmp_path, assignment)
    assert kept["outcome"] == "candidate"
    assert kept["commit"]
    assert kept["drained"] is True
    assert kept["held_nanos"] == 0


def test_every_replacement_is_synced_in_its_directory_after_the_swap(
    make_worker: Make, assignment: Assignment, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    synced, replace = request_journal.full_sync, os.replace

    def watched_fsync(descriptor: int) -> None:
        events.append("sync directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "sync")
        synced(descriptor)

    def watched_replace(source: Any, target: Any) -> None:
        events.append("replace")
        replace(source, target)

    monkeypatch.setattr("relay_worker.sdk_worker.full_sync", watched_fsync)
    monkeypatch.setattr("relay_worker.sdk_worker.os.replace", watched_replace)
    make_worker(ScriptedSandbox(writes())).work(assignment)
    swaps = [index for index, event in enumerate(events) if event == "replace"]
    assert len(swaps) == 2
    for swap in swaps:
        assert events[swap - 1] == "sync"
        assert events[swap + 1] == "sync directory"
    assert events[0] == "sync directory"


def test_what_the_container_and_the_provider_showed_goes_into_the_evidence(
    make_worker: Make, assignment: Assignment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = {"anthropic-ratelimit-tokens-remaining": "2395450"}
    spend = Spent(
        nanos=5,
        held=0,
        requests=2,
        refused=0,
        unresolved=0,
        input_tokens=3,
        output_tokens=4,
        tokens_per_minute=7,
        rate_limits=limits,
        rate_limit_waits=3,
    )
    monkeypatch.setattr(Serving, "spent", lambda self, binding: spend)
    run = writes()
    monkeypatch.delenv(CGROUP_PARENT, raising=False)

    def used(tree: Path, out: Path) -> int | None:
        where = tmp_path / "cgroup" / "system.slice" / f"docker-{'ab' * 32}.scope"
        where.mkdir(parents=True)
        (where / "memory.peak").write_text("734003200\n")
        (where / "cpu.stat").write_text("usage_usec 2500000\n")
        (where / "memory.stat").write_text("anon 209715200\nfile 524288000\n")
        sampler = sandbox_usage.Sampler("ab" * 32, tmp_path / "cgroup")
        sampler.sample()
        sandbox_usage.note(sampler.usage)
        return run(tree, out)

    make_worker(ScriptedSandbox(used)).work(assignment)
    kept = stored(tmp_path, assignment)
    assert kept["peak_memory_bytes"] == 734_003_200
    assert kept["peak_anon_bytes"] == 209_715_200
    assert kept["peak_file_bytes"] == 524_288_000
    assert kept["cpu_seconds"] == 2.5
    assert kept["tokens_per_minute"] == 7
    assert kept["rate_limits"] == limits
    assert kept["rate_limit_waits"] == 3


def test_an_attempt_whose_container_was_not_read_records_no_usage(
    make_worker: Make, assignment: Assignment, tmp_path: Path
) -> None:
    sandbox_usage.note(Usage(1, 1.0))
    make_worker(ScriptedSandbox(writes())).work(assignment)
    kept = stored(tmp_path, assignment)
    assert kept["peak_memory_bytes"] is None
    assert kept["cpu_seconds"] is None
    assert kept["peak_anon_bytes"] is None
    assert kept["peak_file_bytes"] is None


def test_evidence_written_before_the_memory_split_still_reads(
    make_worker: Make, assignment: Assignment, tmp_path: Path
) -> None:
    make_worker(ScriptedSandbox(writes())).work(assignment)
    old = stored(tmp_path, assignment)
    del old["peak_anon_bytes"], old["peak_file_bytes"]
    read = Evidence.model_validate(old)
    assert read.peak_anon_bytes is None
    assert read.peak_file_bytes is None
    with pytest.raises(ValueError, match="peak_file_bytes"):
        Evidence.model_validate(old | {"peak_file_bytes": -1})

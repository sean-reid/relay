"""Recovery of killed attempts from their journals: each case, and the ways it must stay safe."""

import json
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from journal_support import MONTH, leave_killed, sent, settled, unknown

from relay_gateway.journal import fold
from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence, evidence_name, read_bytes
from relay_store.scratch import Scratch
from relay_worker import recovery
from relay_worker.recovery import (
    RECOVERED_DETAIL,
    Invocation,
    LockNotHeldError,
    Recovered,
    recover_attempts,
)
from relay_worker.request_journal import journal_beside
from relay_worker.run import _one_invocation
from relay_worker.spend import prior_spend

RUN = "run-0001"
USD = 10**9


@pytest.fixture
def scratch(tmp_path: Path) -> Scratch:
    return Scratch(tmp_path / "store")


@pytest.fixture
def said() -> list[str]:
    return []


@pytest.fixture
def recover(scratch: Scratch, said: list[str]) -> Iterator[Callable[[], Recovered]]:
    with _one_invocation(scratch) as held:
        yield lambda: recover_attempts(scratch, said.append, held)


def figures(path: Path) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(path.read_text())
    return found


def test_a_journal_with_a_header_only_releases_the_whole_budget(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    path = leave_killed(scratch, RUN, 1)
    assert recover() == Recovered(finalised=(str(path),))
    done = figures(path)
    assert (done["outcome"], done["detail"]) == ("crashed", RECOVERED_DETAIL)
    assert (done["ledger_nanos"], done["held_nanos"], done["requests"]) == (0, 0, 0)
    assert (done["drained"], done["unresolved"], done["held_usd"]) == (True, 0, "0.00")
    assert (done["month"], done["log"], done["task_id"]) == (MONTH, "evidence/api-1.log", "api")


def test_a_settled_request_counts_its_cost_and_the_rest_is_released(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120)))
    recover()
    done = figures(path)
    assert (done["ledger_nanos"], done["held_nanos"], done["requests"]) == (120, 0, 1)
    assert (done["drained"], done["unresolved"]) == (True, 0)
    assert done["ledger_usd"] == "0.00000012"


def test_a_request_sent_and_never_settled_stays_held_at_its_reservation(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120), sent("q2", 700)))
    recover()
    done = figures(path)
    assert (done["ledger_nanos"], done["held_nanos"], done["requests"]) == (120, 700, 2)
    assert (done["drained"], done["unresolved"]) == (False, 1)


def test_an_unknown_request_stays_held(scratch: Scratch, recover: Callable[[], Recovered]) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), unknown("q1")))
    recover()
    done = figures(path)
    assert (done["ledger_nanos"], done["held_nanos"], done["unresolved"]) == (0, 500, 1)


def test_a_duplicate_settle_counts_once(scratch: Scratch, recover: Callable[[], Recovered]) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120), settled("q1", 120)))
    recover()
    assert figures(path)["ledger_nanos"] == 120


def test_a_torn_last_line_is_ignored(scratch: Scratch, recover: Callable[[], Recovered]) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120)))
    journal = journal_beside(path.with_suffix(""))
    with journal.open("ab") as file:
        file.write(b'{"event":"sent","request":"q2","rese')
    recover()
    done = figures(path)
    assert (done["ledger_nanos"], done["held_nanos"], done["requests"]) == (120, 0, 1)


def test_a_damaged_journal_leaves_the_upper_bound_and_says_so(
    scratch: Scratch, recover: Callable[[], Recovered], said: list[str]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500),))
    journal = journal_beside(path.with_suffix(""))
    journal.write_bytes(journal.read_bytes() + b"garbage\n" + b'{"event":"sent"}\n')
    before = path.read_bytes()
    assert recover() == Recovered(damaged=(str(path),))
    assert path.read_bytes() == before
    (message,) = said
    assert str(journal) in message
    assert "whole limit" in message


def test_a_journal_that_belongs_to_another_attempt_is_damage(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    first = leave_killed(scratch, RUN, 1, (sent("q1", 500),))
    second = leave_killed(scratch, RUN, 2)
    shutil.copy(journal_beside(first.with_suffix("")), journal_beside(second.with_suffix("")))
    before = second.read_bytes()
    assert recover().damaged == (str(second),)
    assert second.read_bytes() == before


def test_a_legacy_provisional_file_is_left_and_named_at_every_start(
    scratch: Scratch, recover: Callable[[], Recovered], said: list[str]
) -> None:
    path = leave_killed(scratch, RUN, 1, journal=False)
    before = path.read_bytes()
    assert recover() == Recovered(left=(str(path),))
    assert recover() == Recovered(left=(str(path),))
    assert path.read_bytes() == before
    assert said == [f"{path} has no request journal, so its whole limit stays counted"] * 2


def test_a_journal_with_no_provisional_file_is_ignored(
    scratch: Scratch, recover: Callable[[], Recovered], said: list[str]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500),))
    path.unlink()
    journal = journal_beside(path.with_suffix(""))
    before = journal.read_bytes()
    assert recover() == Recovered()
    assert said == []
    assert journal.read_bytes() == before
    assert not path.exists()


def test_a_final_record_with_a_journal_is_not_touched(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120)))
    done = figures(path)
    done |= {"detail": "", "outcome": "candidate", "ledger_nanos": 77, "held_nanos": 0}
    path.write_text(json.dumps(done))
    before = path.read_bytes()
    assert recover() == Recovered()
    assert path.read_bytes() == before


def test_a_recovered_file_is_final_and_is_not_written_again(
    scratch: Scratch,
    recover: Callable[[], Recovered],
    said: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120), sent("q2", 7)))
    assert recover().finalised == (str(path),)
    once = path.read_bytes()
    writes: list[tuple[Any, ...]] = []
    replace = FileEvidence.replace

    def counting(self: FileEvidence, *args: Any, **kwargs: Any) -> bool:
        writes.append(args)
        return replace(self, *args, **kwargs)

    monkeypatch.setattr(FileEvidence, "replace", counting)
    said.clear()
    assert recover() == Recovered()
    assert (writes, said, path.read_bytes()) == ([], [], once)


def test_a_write_that_fails_leaves_the_file_and_the_rerun_writes_the_same_bytes(
    scratch: Scratch,
    tmp_path: Path,
    recover: Callable[[], Recovered],
    said: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = (sent("q1", 500), settled("q1", 120), sent("q2", 700))
    path = leave_killed(scratch, RUN, 1, entries)
    twin = Scratch(tmp_path / "twin")
    twin_path = leave_killed(twin, RUN, 1, entries)
    with _one_invocation(twin) as twin_held:
        recover_attempts(twin, lambda message: None, twin_held)

    replace = FileEvidence.replace
    attempts: list[int] = []

    def flaky(self: FileEvidence, *args: Any, **kwargs: Any) -> bool:
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("the disk went away")
        return replace(self, *args, **kwargs)

    monkeypatch.setattr(FileEvidence, "replace", flaky)
    before = path.read_bytes()
    assert recover() == Recovered(left=(str(path),))
    assert path.read_bytes() == before
    assert "the disk went away" in said[0]
    assert recover() == Recovered(finalised=(str(path),))
    assert path.read_bytes() == twin_path.read_bytes()


def test_a_kill_in_the_middle_of_the_write_leaves_the_old_file_and_the_rerun_finishes(
    scratch: Scratch, recover: Callable[[], Recovered], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500),))
    before = path.read_bytes()

    def killed(target: Path, data: bytes) -> None:
        target.write_bytes(data[: len(data) // 2])
        raise KeyboardInterrupt

    monkeypatch.setattr("relay_store.fsio.write", killed)
    with pytest.raises(KeyboardInterrupt):
        recover()
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert [found.data is not None for found in FileEvidence(scratch).read_every()] == [True]
    assert recover().finalised == (str(path),)
    assert figures(path)["held_nanos"] == 500


def test_a_competing_writer_wins_and_recovery_leaves_its_file(
    scratch: Scratch,
    recover: Callable[[], Recovered],
    said: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500),))
    replace = FileEvidence.replace

    def lose_the_race(self: FileEvidence, *args: Any, **kwargs: Any) -> bool:
        path.write_text(json.dumps(figures(path) | {"detail": "", "outcome": "candidate"}))
        return replace(self, *args, **kwargs)

    monkeypatch.setattr(FileEvidence, "replace", lose_the_race)
    competitor = json.dumps(figures(path) | {"detail": "", "outcome": "candidate"})
    assert recover() == Recovered(left=(str(path),))
    assert path.read_text() == competitor
    assert "changed while recovering" in said[0]


def test_recovery_will_not_run_without_the_worker_lock(scratch: Scratch, tmp_path: Path) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500),))
    before = path.read_bytes()
    with _one_invocation(scratch) as held:
        pass
    with pytest.raises(LockNotHeldError):
        recover_attempts(scratch, print, held)
    with pytest.raises(LockNotHeldError, match="nothing holds"):
        recover_attempts(scratch, print, Invocation(scratch.root))
    other = Scratch(tmp_path / "other")
    with _one_invocation(other) as elsewhere, pytest.raises(LockNotHeldError):
        recover_attempts(scratch, print, elsewhere)
    assert path.read_bytes() == before


def test_a_released_invocation_refuses_before_reading_anything(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
) -> None:
    leave_killed(scratch, RUN, 1, (sent("q1", 500),))
    with _one_invocation(scratch) as held:
        monkeypatch.setattr(recovery, "read_bytes", lambda path: pytest.fail("ran"))
        held.held = False
        with pytest.raises(LockNotHeldError):
            recover_attempts(scratch, print, held)


def test_after_recovery_the_spend_is_the_journals_figures_and_the_task_has_room(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120), sent("q2", 700)))
    leave_killed(scratch, RUN, 2, (sent("q3", 40), settled("q3", 30)), task="docs")
    files = FileEvidence(scratch)
    before = prior_spend(files, RUN, ["api", "docs"], MONTH, lambda message: None)
    assert (before.month_nanos, before.run_nanos) == (2 * USD, 2 * USD)
    recover()
    after = prior_spend(files, RUN, ["api", "docs"], MONTH, lambda message: None)
    assert (after.month_nanos, after.run_nanos) == (120 + 700 + 30, 120 + 700 + 30)
    assert after.task_nanos == {"api": 820, "docs": 30}
    assert after.task_nanos["api"] < USD


def test_the_journal_and_the_final_record_agree_on_what_was_spent(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 500), settled("q1", 120), sent("q2", 700)))
    folded = fold(read_bytes(journal_beside(path.with_suffix(""))).splitlines(keepends=True))  # type: ignore[union-attr]
    assert folded is not None
    recover()
    done = figures(path)
    assert done["ledger_nanos"] == folded.settled_nanos
    assert done["held_nanos"] == folded.held_nanos
    assert done["detail"] != PROVISIONAL_DETAIL
    assert evidence_name(RUN) in str(path)


def test_a_journal_over_the_evidence_cap_still_recovers(
    scratch: Scratch, recover: Callable[[], Recovered]
) -> None:
    path = leave_killed(scratch, RUN, 1)
    journal = journal_beside(path.with_suffix(""))
    lines = []
    for n in range(12_000):
        lines.append(json.dumps(sent(f"q{n}", 5), separators=(",", ":")))
        lines.append(json.dumps(settled(f"q{n}", 3), separators=(",", ":")))
    journal.write_bytes(journal.read_bytes() + ("\n".join(lines) + "\n").encode())
    assert journal.stat().st_size > 1 << 20
    assert recover().finalised == (str(path),)
    done = figures(path)
    assert (done["ledger_nanos"], done["held_nanos"], done["requests"]) == (36_000, 0, 12_000)


def test_a_journal_over_its_cap_is_named_as_too_big_and_not_as_damaged(
    scratch: Scratch,
    recover: Callable[[], Recovered],
    said: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 5),))
    before = path.read_bytes()
    monkeypatch.setattr(recovery, "JOURNAL_CAP", 20)
    assert recover() == Recovered(damaged=(str(path),))
    assert path.read_bytes() == before
    (message,) = said
    assert "is over 20 bytes" in message
    assert "damaged" not in message


def test_a_damaged_journal_is_not_named_as_too_big(
    scratch: Scratch, recover: Callable[[], Recovered], said: list[str]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 5),))
    journal = journal_beside(path.with_suffix(""))
    journal.write_bytes(journal.read_bytes() + b"garbage\n" + b"{}\n")
    recover()
    (message,) = said
    assert "damaged" in message
    assert "is over" not in message


def test_a_journal_whose_limit_is_not_the_records_is_not_this_attempts(
    scratch: Scratch, recover: Callable[[], Recovered], said: list[str]
) -> None:
    path = leave_killed(scratch, RUN, 1, (sent("q1", 5),), journal_limit=USD // 2)
    before = path.read_bytes()
    assert recover() == Recovered(damaged=(str(path),))
    assert path.read_bytes() == before
    assert "not this attempt's" in said[0]

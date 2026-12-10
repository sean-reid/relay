"""The digest of an evidence object: what it keeps, how it splits, and that it agrees with the
readers it stands in for."""

import hashlib
import json
import random
import threading
import time
from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.evidence import Evidence
from relay_store import evidence_digest
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_items import ITEM_LIMIT, s
from relay_store.evidence import PROVISIONAL_DETAIL, UNAVAILABLE, Found
from relay_store.evidence_digest import (
    CHUNK_BYTES,
    PARTITION,
    VERSION,
    DigestedEvidence,
    Document,
    DynamoDigests,
    Loaded,
    Stamped,
    _Filing,
    encode,
)
from relay_store.metering import MAX_TEXT, Meter, Shown, fields_of, meter_of

TASKS, ATTEMPTS = 12, 10


def base(**changes: Any) -> dict[str, Any]:
    item = Evidence(
        run_id="run-00000001",
        task_id="t1",
        attempt_id="t1-1",
        number=1,
        model="m",
        effort="e",
        max_output_tokens=1,
        max_turns=1,
        outcome="candidate",
        month="2026-11",
        ledger_nanos=7,
        held_nanos=3,
        ledger_usd="0.000000007",
    )
    return {**item.model_dump(mode="json"), **changes}


def widest() -> Stamped:
    meter = meter_of(
        base(
            model="m" * MAX_TEXT,
            effort="e" * MAX_TEXT,
            month="2026-11-30T23:59",
            turns=2**63 - 1,
            requests=2**63 - 1,
            input_tokens=2**63 - 1,
            output_tokens=2**63 - 1,
            ledger_nanos=2**63 - 1,
            held_nanos=2**63 - 1,
            ledger_usd="999999999999999.999999999999",
            subject_replaced=False,
        )
    )
    assert meter is not None
    return Stamped(t="t" * 63, a="t" * 63 + "-999999999", e="e" * 80, m=meter)


def test_the_widest_entry_and_a_full_run_fit_two_items_with_room_to_spare() -> None:
    entry = widest()
    size = len(entry.model_dump_json())
    full = encode([entry] * (TASKS * ATTEMPTS))
    print(
        f"widest entry {size} bytes; {TASKS} tasks of {ATTEMPTS} attempts {sum(map(len, full))} bytes"
    )
    assert size < 1000
    assert len(full) <= 2
    assert max(len(text) for text in full) < ITEM_LIMIT // 3


@pytest.mark.parametrize("attempts", [1_000, 5_000])
def test_a_run_with_very_many_attempts_splits_under_the_item_limit(attempts: int) -> None:
    documents = encode([widest()] * attempts)
    assert len(documents) > 1
    assert max(len(text) for text in documents) <= CHUNK_BYTES + 1000
    assert max(len(text) for text in documents) < ITEM_LIMIT // 3
    rebuilt = [entry for text in documents for entry in Document.model_validate_json(text).e]
    assert rebuilt == [widest()] * attempts
    assert all(json.loads(text)["v"] == VERSION for text in documents)


SCHEMAS_PINNED = {evidence_digest.FORMAT: "41694ace8f"}
BYTES_PINNED = {evidence_digest.FORMAT: "fc63f37ddc"}


def fixed_entries() -> list[Stamped]:
    found = []
    variants: list[tuple[bool | None, dict[str, Any]]] = [
        (None, {}),
        (True, {"month": None}),
        (False, {"detail": "x", "held_nanos": 0}),
    ]
    for number, (flag, changes) in enumerate(variants):
        meter = meter_of(base(attempt_id=f"t1-{number}", **changes))
        assert meter is not None
        found.append(Stamped(t="t1", a=f"t1-{number}", e=f"etag-{number}", m=meter, x=flag))
    return found


def test_the_version_is_the_format_and_a_schema_change_has_to_say_so() -> None:
    assert str(evidence_digest.FORMAT) == VERSION
    schemas = [model.model_json_schema() for model in (Evidence, Meter, Shown, Stamped)]
    schemas[3]["properties"].pop("x")
    found = hashlib.sha256(json.dumps(schemas, sort_keys=True).encode()).hexdigest()[:10]
    assert SCHEMAS_PINNED.get(evidence_digest.FORMAT) == found, (
        f"the schemas behind a digest changed to {found}. Pinning this hash under the same FORMAT "
        "keeps every digest already filed, so do it only if nothing a digest holds changed its "
        "meaning. A change in meaning, such as a different month, figure or default, needs a new "
        "FORMAT, the results in meter_results.json recorded again, and the new hash pinned."
    )


def test_the_bytes_a_digest_is_written_as_are_pinned_to_the_format() -> None:
    written = "\n".join(encode(fixed_entries()))
    found = hashlib.sha256(written.encode()).hexdigest()[:10]
    assert BYTES_PINNED.get(evidence_digest.FORMAT) == found, (
        f"encode gives other bytes ({found}) than the ones pinned under FORMAT "
        f"{evidence_digest.FORMAT}. A digest already filed would be read with the old layout: "
        "raise FORMAT unless the bytes still mean the same, then pin the new hash."
    )


def test_a_figure_or_text_too_large_to_keep_is_not_filed() -> None:
    assert meter_of(base(model="m" * (MAX_TEXT + 1))) is None
    assert meter_of(base(turns=2**63)) is None
    assert meter_of(base(month="2026-" + "1" * 20)) is None


def old_spent(data: dict[str, Any], run_id: str, task_id: str, attempt_id: str) -> int | None:
    """The report's reading of what an attempt cost, as it was written before digests."""
    if (data.get("run_id"), data.get("task_id"), data.get("attempt_id")) != (
        run_id,
        task_id,
        attempt_id,
    ):
        return None
    if data.get("detail") == PROVISIONAL_DETAIL:
        return None
    settled, held = data.get("ledger_nanos"), data.get("held_nanos", 0)
    if any(
        not isinstance(each, int) or isinstance(each, bool) or each < 0 for each in (settled, held)
    ):
        return None
    return int(settled) + int(held)  # type: ignore[arg-type]


ODD: list[Any] = [
    None,
    True,
    False,
    -1,
    0,
    5,
    1.5,
    "7",
    "x",
    "0.00",
    "12.345678",
    [],
    {},
    2**70,
    "m" * 200,
]


def test_a_meter_reads_any_object_as_the_report_and_the_budget_do() -> None:
    rng = random.Random(11)
    names = [name for name in base() if not name.endswith("_id") or name == "ledger_usd"]
    for _ in range(3000):
        data = base()
        for name in rng.sample(names, rng.randint(0, 4)):
            if rng.random() < 0.15:
                data.pop(name)
            else:
                data[name] = rng.choice(ODD)
        if rng.random() < 0.1:
            data["detail"] = PROVISIONAL_DETAIL
        meter = meter_of(data)
        try:
            accepted = Evidence.model_validate(data)
        except ValueError:
            accepted = None
        if meter is None:
            assert any(
                isinstance(value, (int, str)) and len(str(value)) > 16 for value in data.values()
            )
            continue
        assert meter.ok is (accepted is not None)
        assert meter.shown.model_dump() == fields_of(data)
        assert list(meter.shown.model_dump()) == list(fields_of(data))
        assert meter.spent == old_spent(data, "run-00000001", "t1", "t1-1")
        if accepted is not None:
            assert meter.month == accepted.month
            assert (meter.ledger or 0, meter.held or 0) == (
                accepted.ledger_nanos,
                accepted.held_nanos,
            )
            for month in ("2026-11", "2026-10"):
                for unstamped in (True, False):
                    assert meter.counts_toward(month, unstamped=unstamped) is (
                        accepted.counts_toward(month, unstamped=unstamped)
                    )


def test_a_meter_survives_a_round_trip_and_refuses_extra_or_mistyped_fields() -> None:
    meter = meter_of(base())
    assert meter is not None
    assert Meter.model_validate_json(meter.model_dump_json()) == meter
    loose = json.loads(meter.model_dump_json())
    for broken in ({**loose, "extra": 1}, {**loose, "ok": 1}, {**loose, "ledger": True}):
        with pytest.raises(ValidationError):
            Meter.model_validate(broken)


class Saves:
    def __init__(self) -> None:
        self.runs: dict[str, list[str]] = {}

    def load(self, run_id: str | None) -> Loaded:
        raise AssertionError("not used")

    def save(
        self, run_id: str, documents: list[str], extra: set[int], stop: threading.Event
    ) -> None:
        self.runs[run_id] = documents

    def flag(self, flags: Mapping[str, Mapping[tuple[str, str], bool]], until: float) -> None:
        raise AssertionError("not used")


@pytest.mark.parametrize(
    ("unreadable", "dropped"), [("run-a", {"run-gone"}), ("run-b", {"run-gone"}), ("", set())]
)
def test_only_a_run_with_no_objects_left_is_dropped(unreadable: str, dropped: set[str]) -> None:
    entry = widest()
    runs = ("run-a", "run-b", "run-gone")
    saves = Saves()
    filing = _Filing(
        saves,
        Loaded({run: {(entry.t, entry.a): entry} for run in runs}, {run: {0} for run in runs}),
    )
    for run in ("run-a", "run-b"):
        if run != unreadable:
            filing.add(run, entry.t, entry.a, entry)
        else:
            filing.note(Found(run, "", None, UNAVAILABLE))
    if not unreadable:
        filing.note(Found("", "", None, UNAVAILABLE))
    filing.finish()
    filing.settle()
    assert saves.runs == {run: [] for run in dropped}


class Clock:
    """A monotonic clock that only moves when a read of the fake client advances it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class Slow:
    """A table client whose every read takes `seconds` of `clock`, counting the reads."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self.clock = clock
        self.seconds = seconds
        self.reads = 0

    def query(self, **_: Any) -> dict[str, Any]:
        self.reads += 1
        self.clock.now += self.seconds
        return {"Items": []}


class Watched(DynamoDigests):
    """Digests that record how a flagging job ended."""

    def __init__(self, client: Slow) -> None:
        super().__init__("table", client)  # type: ignore[arg-type]
        self.ended = threading.Event()
        self.error: BaseException | None = None

    def flag(self, flags: Mapping[str, Mapping[tuple[str, str], bool]], until: float) -> None:
        try:
            super().flag(flags, until)
        except BaseException as error:
            self.error = error
            raise
        finally:
            self.ended.set()


def slow_client(monkeypatch: pytest.MonkeyPatch, seconds: float) -> Slow:
    clock = Clock()
    monkeypatch.setattr(evidence_digest, "time", clock)
    return Slow(clock, seconds)


def test_a_flagging_job_that_runs_out_of_time_ends_at_its_next_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = slow_client(monkeypatch, 0.1)
    digests = DynamoDigests("table", client)  # type: ignore[arg-type]
    flags = {f"run-{number}": {("t", "a"): True} for number in range(20)}
    with pytest.raises(TimeoutError):
        digests.flag(flags, client.clock.now + 0.25)
    assert client.reads == 3


class Holding(Slow):
    """A table with one unflagged chunk, whose reads take `seconds` of `clock`."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        super().__init__(clock, seconds)
        self.puts = 0

    def query(self, **_: Any) -> dict[str, Any]:
        super().query()
        document = encode([widest().model_copy(update={"t": "t", "a": "t-1"})])[0]
        return {"Items": [{"pk": s(PARTITION), "sk": s("run-a#0"), "digest": s(document)}]}

    def put_item(self, **_: Any) -> None:
        self.puts += 1


@pytest.mark.parametrize(("allowed", "puts"), [(5.0, 1), (0.05, 0)])
def test_a_flagging_job_whose_time_runs_out_after_a_read_does_not_write(
    monkeypatch: pytest.MonkeyPatch, allowed: float, puts: int
) -> None:
    clock = Clock()
    monkeypatch.setattr(evidence_digest, "time", clock)
    client = Holding(clock, 0.1)
    digests = DynamoDigests("table", client)  # type: ignore[arg-type]
    until = clock.now + allowed
    if puts:
        digests.flag({"run-a": {("t", "t-1"): True}}, until)
    else:
        with pytest.raises(TimeoutError):
            digests.flag({"run-a": {("t", "t-1"): True}}, until)
    assert (client.reads, client.puts) == (1, puts)


def test_flagging_does_not_start_when_the_time_is_already_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = slow_client(monkeypatch, 0.0)
    submitted: list[Any] = []

    class Spy:
        def submit(self, *args: Any) -> None:
            submitted.append(args)

    evidence = DigestedEvidence(None, DynamoDigests("table", client))  # type: ignore[arg-type]
    monkeypatch.setattr(evidence_digest, "WRITE_SECONDS", 0.0)
    monkeypatch.setattr(evidence_digest, "_WRITERS", Spy())
    evidence.file_flags({"run-a": {("t", "a"): True}})
    assert submitted == []
    assert client.reads == 0


def test_a_timed_out_flagging_job_stops_reading_in_its_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = slow_client(monkeypatch, 0.1)
    digests = Watched(client)
    evidence = DigestedEvidence(None, digests)  # type: ignore[arg-type]
    monkeypatch.setattr(evidence_digest, "WRITE_SECONDS", 0.25)
    evidence.file_flags({f"run-{number}": {("t", "a"): True} for number in range(20)})
    assert digests.ended.wait(5)
    assert isinstance(digests.error, TimeoutError)
    assert client.reads == 3


class SlowPuts:
    """A table client whose writes take `seconds`, recording each one."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.writes: list[str] = []

    def put_item(self, **kept: Any) -> None:
        time.sleep(self.seconds)
        self.writes.append(kept["Item"]["sk"]["S"])

    def delete_item(self, **kept: Any) -> None:
        time.sleep(self.seconds)
        self.writes.append("delete " + kept["Key"]["sk"]["S"])


def test_a_save_that_is_running_when_the_read_ends_writes_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = SlowPuts(0.1)
    monkeypatch.setattr(evidence_digest, "WRITE_SECONDS", 0.15)
    monkeypatch.setattr(evidence_digest, "CHUNK_BYTES", 300)
    filing = _Filing(DynamoDigests("table", client), Loaded({}, {}))  # type: ignore[arg-type]
    entry = widest()
    for run in ("run-a", "run-b"):
        for number in range(10):
            filing.add(run, "t", f"t-{number}", entry.model_copy(update={"a": f"t-{number}"}))
    filing.finish()
    filing.settle()
    seen = len(client.writes)
    time.sleep(0.6)
    assert len(client.writes) <= seen + 2
    assert len(client.writes) < 8


def test_two_requests_filing_one_run_at_once_leave_one_entry_for_each_attempt(
    dynamo: DynamoRecords,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(evidence_digest, "CHUNK_BYTES", 2000)
    digests = DynamoDigests(dynamo.table_name, dynamo.client)
    meter = meter_of(base())
    assert meter is not None

    def entries(etag: str, count: int) -> list[Stamped]:
        return [
            Stamped(t="t", a=f"t-{number}", e=f"{etag}-{number}", m=meter)
            for number in range(count)
        ]

    def filed(etag: str, count: int) -> None:
        documents = encode(entries(etag, count))
        digests.save("run-race", documents, set(), threading.Event())

    for _ in range(5):
        threads = [
            threading.Thread(target=filed, args=("a", 120)),
            threading.Thread(target=filed, args=("b", 80)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        loaded = digests.load("run-race")
        assert not loaded.failed
        found = loaded.entries["run-race"]
        assert set(found) <= {("t", f"t-{number}") for number in range(120)}
        assert {entry.e.split("-")[0] for entry in found.values()} <= {"a", "b"}


class Refusing:
    def query(self, **_: Any) -> dict[str, Any]:
        raise OSError("the table is away")


def test_every_run_whose_flags_could_not_be_filed_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    digests = DynamoDigests("table", Refusing())  # type: ignore[arg-type]
    flags = {f"run-{number}": {("t", "a"): True} for number in range(5)}
    with (
        caplog.at_level("WARNING", logger="relay_store.digest"),
        pytest.raises(OSError, match="away"),
    ):
        digests.flag(flags, time.monotonic() + 5)
    assert [record.getMessage() for record in caplog.records] == [
        "attempt flags were not filed for a run (OSError)"
    ] * 5

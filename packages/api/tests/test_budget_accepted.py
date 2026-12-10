"""GET /budget's accepted count: filed with the digests, read from the attempt records only for
attempts that can still change, and the same number as reading every attempt's record."""

import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import httpx2
import pytest
from digest_support import both, s3_of, stored
from idp_fixture import FakeIdp
from perf_seed import DAMAGED_RUNS, last_month, seed
from pydantic import BaseModel, ConfigDict, ValidationError
from spend_fixture import NOW_MONTH, evidence, keep

from api_server import access_token, make_app, serve
from records_fixture import make_attempt, make_task, move
from relay_domain.evidence import Evidence
from relay_domain.states import AttemptState
from relay_store import evidence_digest
from relay_store.backend import Backend
from relay_store.calls import watch
from relay_store.evidence import reading
from relay_store.evidence_digest import (
    PARTITION,
    DigestedEvidence,
    DynamoDigests,
    Stamped,
    encode,
)
from relay_store.metering import Meter, Shown

pytestmark = pytest.mark.docker

A = AttemptState
ROUTES: dict[str, tuple[AttemptState, ...]] = {
    "claimed": (),
    "running": (A.RUNNING,),
    "submitted": (A.RUNNING, A.SUBMITTED),
    "accepted": (A.RUNNING, A.SUBMITTED, A.ACCEPTED),
    "rejected": (A.RUNNING, A.SUBMITTED, A.REJECTED),
    "fenced": (A.FENCED,),
    "timed-out": (A.RUNNING, A.TIMED_OUT),
    "crashed": (A.RUNNING, A.CRASHED),
    "cancelled": (A.CANCELLED,),
}
CAN_STILL_CHANGE = {"claimed", "running", "submitted"}


def add_attempts(cloud: Backend, run_id: str) -> None:
    """One task for each state an attempt can be in, with the evidence it left."""
    for name, steps in ROUTES.items():
        task = make_task(cloud.records, run_id, f"state-{name}")
        attempt = make_attempt(cloud.records, task, 1)
        for step, target in enumerate(steps):
            attempt = move(cloud.records, attempt, target, minutes=step + 1)
        keep(cloud, evidence(run_id, f"state-{name}", 1, settled="0.5"))


def accepted_by_records(cloud: Backend) -> int:
    """The count the long way: the attempt record of every usable evidence object of the month."""
    total = 0
    with reading(cloud.evidence.read_every()) as every:
        for found in every:
            if found.data is None:
                continue
            try:
                item = Evidence.model_validate(found.data)
            except ValidationError:
                continue
            if item.counts_toward(NOW_MONTH, unstamped=True):
                attempts = cloud.records.attempts(item.run_id, item.task_id)
                total += any(
                    a.attempt_id == item.attempt_id and a.state is A.ACCEPTED for a in attempts
                )
    return total


@pytest.fixture
def pair(cloud: Backend, idp: FakeIdp) -> Iterator[Callable[[str], tuple[str, str]]]:
    with both(cloud, idp) as ask:
        yield ask


def flags(cloud: Backend) -> dict[tuple[str, str], bool | None]:
    """The accepted flag filed for each attempt, by task and attempt id."""
    found: dict[tuple[str, str], bool | None] = {}
    for item in stored(cloud).values():
        for entry in json.loads(item["digest"]["S"])["e"]:
            found[entry["t"], entry["a"]] = entry.get("x")
    return found


def test_the_count_is_the_one_the_attempt_records_give_in_every_state(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, 3)
    add_attempts(cloud, runs[0])
    plain, digested = pair("/budget")
    assert digested == plain
    first = json.loads(digested)
    assert first["accepted"] == accepted_by_records(cloud)
    assert pair("/budget")[1] == digested

    filed = flags(cloud)
    for name in ROUTES:
        key = (f"state-{name}", f"state-{name}-1")
        assert filed[key] is (None if name in CAN_STILL_CHANGE else name == "accepted"), name

    task = cloud.records.tasks(runs[0])
    assert {t.task_id for t in task} >= {f"state-{name}" for name in ROUTES}
    for name, final in (
        ("running", A.CRASHED),
        ("submitted", A.ACCEPTED),
        ("claimed", A.CANCELLED),
    ):
        attempt = cloud.records.attempts(runs[0], f"state-{name}")[0]
        for step, target in enumerate(_to(attempt.state, final)):
            attempt = move(cloud.records, attempt, target, minutes=10 + step)
        plain, digested = pair("/budget")
        assert digested == plain, name
    after = json.loads(pair("/budget")[1])
    assert after["accepted"] == first["accepted"] + 1 == accepted_by_records(cloud)
    assert flags(cloud)[("state-submitted", "state-submitted-1")] is True
    assert flags(cloud)[("state-running", "state-running-1")] is False


def _to(now: AttemptState, final: AttemptState) -> list[AttemptState]:
    """The moves from `now` to `final` that the transitions allow."""
    if now is A.CLAIMED:
        return [final]
    if now is A.RUNNING:
        return [final] if final is A.CRASHED else [A.SUBMITTED, final]
    return [final]


def test_a_flag_is_filed_only_for_an_attempt_that_cannot_change(
    cloud: Backend, idp: FakeIdp
) -> None:
    run = seed(cloud, 1)[0]
    add_attempts(cloud, run)
    with serve(make_app(cloud, idp)) as url:
        body = json.loads(_get(url, idp, "/budget"))
    assert body["accepted"] == accepted_by_records(cloud)
    open_keys = {(f"state-{name}", f"state-{name}-1") for name in CAN_STILL_CHANGE}
    assert {key for key, flag in flags(cloud).items() if flag is None} == open_keys


def _get(url: str, idp: FakeIdp, path: str) -> str:
    headers = {"Authorization": f"Bearer {access_token(idp)}"}
    response = httpx2.get(url + path, headers=headers, timeout=600)
    assert response.status_code == 200, response.text
    return response.text


def timed(lines: list[str], url: str, idp: FakeIdp, path: str = "/budget") -> dict[str, Any]:
    """The request log line of one request, waited for up to five seconds."""
    before = len(lines)
    _get(url, idp, path)
    deadline = time.monotonic() + 5
    while len(lines) == before:
        assert time.monotonic() < deadline, "the request was not logged"
        time.sleep(0.005)
    return json.loads(lines[-1])  # type: ignore[no-any-return]


def calls_of(cloud: Backend, idp: FakeIdp, runs: int, start: int = 0) -> dict[str, Any]:
    """The store calls of a request for the budget that finds the digests current."""
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    lines: list[str] = []
    seed(cloud, runs, start=start)
    with serve(make_app(cloud, idp, request_seconds=600, log_line=lines.append)) as url:
        last = timed(lines, url, idp)
        for _ in range(8):
            now = timed(lines, url, idp)
            if now["ddb_calls"] == last["ddb_calls"]:
                break
            last = now
        return now


def test_the_store_calls_do_not_grow_with_the_runs(cloud: Backend, idp: FakeIdp) -> None:
    few = calls_of(cloud, idp, 5)
    many = calls_of(cloud, idp, 45, start=5)
    print(f"\n5 runs: {few['ddb_calls']} DynamoDB calls; 50 runs: {many['ddb_calls']}")
    orphans = sum(5 <= position < 50 for position in DAMAGED_RUNS)
    assert few["ddb_calls"] == 2
    assert many["ddb_calls"] == few["ddb_calls"]
    assert many["s3_calls"] == few["s3_calls"] + 2 * orphans


def test_digests_filed_without_the_flag_are_read_and_filed_again_once(
    cloud: Backend, pair: Callable[[str], tuple[str, str]], idp: FakeIdp
) -> None:
    run = seed(cloud, 3)[1]
    add_attempts(cloud, run)
    expected = pair("/budget")[1]
    unflag(cloud)
    assert all(flag is None for flag in flags(cloud).values())
    plain, digested = pair("/budget")
    assert digested == plain == expected
    assert flags(cloud)[("state-accepted", "state-accepted-1")] is True
    assert sum(flag is None for flag in flags(cloud).values()) == len(CAN_STILL_CHANGE)


def put_item(cloud: Backend, sort_key: str, text: str) -> None:
    cloud.records.client.put_item(  # type: ignore[attr-defined]
        TableName=cloud.records.table_name,  # type: ignore[attr-defined]
        Item={"pk": {"S": PARTITION}, "sk": {"S": sort_key}, "digest": {"S": text}},
    )


def unflag(cloud: Backend) -> None:
    """Every digest as an earlier release filed it: no flags."""
    for sort_key, item in stored(cloud).items():
        document = json.loads(item["digest"]["S"])
        for entry in document["e"]:
            entry.pop("x", None)
        put_item(cloud, sort_key, json.dumps(document, separators=(",", ":")))


def runs_with_flags(cloud: Backend) -> set[str]:
    """The runs with a flag filed, none of which may lack one on an attempt that has a record."""
    flagged = set()
    for sort_key, item in stored(cloud).items():
        entries = json.loads(item["digest"]["S"])["e"]
        missing = {"x" not in entry for entry in entries if not entry["t"].startswith("stray-")}
        assert len(missing) == 1, sort_key
        if missing == {False}:
            flagged.add(sort_key.split("#")[0])
    return flagged


def test_the_first_request_after_a_release_costs_at_most_twice_what_it_did_before(
    cloud: Backend, idp: FakeIdp
) -> None:
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    runs = seed(cloud, 50)
    lines: list[str] = []
    with (
        serve(make_app(cloud, idp, request_seconds=600, log_line=lines.append)) as url,
        serve(
            make_app(cloud, idp, request_seconds=600, log_line=lines.append, digests=False)
        ) as old,
    ):
        for _ in range(8):
            if timed(lines, url, idp)["ddb_calls"] == 2:
                break
        unflag(cloud)
        first = timed(lines, url, idp)
        later = [first["ddb_calls"]]
        for _ in range(8):
            later.append(timed(lines, url, idp)["ddb_calls"])
            if later[-1] == 2:
                break
        before = timed(lines, old, idp)
    print(f"\nafter a release: {later}; before: {before['ddb_calls']}")
    assert first["ddb_calls"] <= 2 * before["ddb_calls"]
    assert later[-1] == 2
    assert runs_with_flags(cloud) == {run for at, run in enumerate(runs) if not last_month(at)}


def damage_attempt(cloud: Backend, run_id: str) -> None:
    client = cloud.records.client  # type: ignore[attr-defined]
    table = cloud.records.table_name  # type: ignore[attr-defined]
    found = client.query(
        TableName=table,
        KeyConditionExpression="pk = :p AND begins_with(sk, :s)",
        ExpressionAttributeValues={":p": {"S": f"RUN#{run_id}"}, ":s": {"S": "ATTEMPT#"}},
    )["Items"]
    found[0]["record"] = {"S": "{not json"}
    client.put_item(TableName=table, Item=found[0])


def test_a_damaged_run_of_another_month_does_not_touch_this_months_page(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, 12)
    healthy = json.loads(pair("/budget")[1])
    damage_attempt(cloud, runs[5])
    client = cloud.records.client  # type: ignore[attr-defined]
    client.delete_item(
        TableName=cloud.records.table_name,  # type: ignore[attr-defined]
        Key={"pk": {"S": f"RUN#{runs[11]}"}, "sk": {"S": "RUN"}},
    )
    unflag(cloud)
    plain, digested = pair("/budget")
    assert digested == plain
    assert json.loads(digested)["accepted"] == healthy["accepted"]
    filed = [
        entry.get("x")
        for item in stored(cloud).values()
        for entry in json.loads(item["digest"]["S"])["e"]
    ]
    assert sum(flag is not None for flag in filed) > 100
    assert sum(flag is None for flag in filed) >= 32
    full, short = pair("/budget?month=2026-10")
    assert short == full


def test_a_past_month_is_counted_the_same_way(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    seed(cloud, 12)
    plain, digested = pair("/budget?month=2026-10")
    assert digested == plain
    assert json.loads(digested)["attempts"] > 0
    assert pair("/budget?month=2026-10")[1] == plain


def test_filing_that_fails_or_runs_out_of_time_leaves_the_page_right(
    cloud: Backend,
    pair: Callable[[str], tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    seed(cloud, 6)
    expected = pair("/budget")[0]

    def fails(
        self: DynamoDigests, found: Mapping[str, Mapping[tuple[str, str], bool]], until: float
    ) -> None:
        raise OSError("the table is away")

    def slow(
        self: DynamoDigests, found: Mapping[str, Mapping[tuple[str, str], bool]], until: float
    ) -> None:
        time.sleep(1.0)

    for replacement in (fails, slow):
        unflag(cloud)
        monkeypatch.setattr(DynamoDigests, "flag", replacement)
        monkeypatch.setattr(evidence_digest, "WRITE_SECONDS", 0.2)
        caplog.clear()
        started = time.monotonic()
        assert pair("/budget")[1] == expected
        assert time.monotonic() - started < 30
        assert "attempt flags were not filed" in caplog.text
        assert all(flag is None for flag in flags(cloud).values())


def test_an_old_reader_refuses_a_document_with_flags_and_reads_one_without() -> None:
    class OldStamped(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

        t: str
        a: str
        e: str
        m: Meter

    class Old(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

        v: str
        e: list[OldStamped]

    meter = Meter(
        ok=True,
        month="2026-11",
        ledger=1,
        held=0,
        provisional=False,
        shown=Shown(
            model="m",
            effort=None,
            turns=None,
            requests=None,
            input_tokens=None,
            output_tokens=None,
            subject_replaced=None,
            ledger_usd=None,
        ),
    )
    plain = Stamped(t="t", a="a", e="e", m=meter)
    (without,) = encode([plain])
    (with_flag,) = encode([plain.model_copy(update={"x": True})])
    assert len(Old.model_validate_json(without).e) == 1
    with pytest.raises(ValidationError):
        Old.model_validate_json(with_flag)


@pytest.mark.parametrize("by_save", [False, True])
def test_a_chunk_another_request_wrote_meanwhile_is_not_overwritten(
    cloud: Backend,
    pair: Callable[[str], tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    by_save: bool,
) -> None:
    run = seed(cloud, 3)[1]
    pair("/budget")
    unflag(cloud)
    key = f"{run}#000"
    theirs = json.loads(stored(cloud)[key]["digest"]["S"])
    theirs["e"] = theirs["e"][:-1]
    text = json.dumps(theirs, separators=(",", ":"))
    real = evidence_digest._flagged
    assert cloud.digested is not None
    digests = cloud.digested.digests
    writes: list[str] = []

    def raced(item: Any, found: Mapping[tuple[str, str], bool]) -> str | None:
        made = real(item, found)
        if item["sk"]["S"] == key and not writes:
            writes.append(key)
            if by_save:
                digests.save(run, [text], set(), threading.Event())
            else:
                put_item(cloud, key, text)
        return made

    monkeypatch.setattr(evidence_digest, "_flagged", raced)
    pair("/budget")
    assert writes == [key]
    kept = json.loads(stored(cloud)[key]["digest"]["S"])
    for entry in kept["e"]:
        entry.pop("x", None)
    assert kept == theirs


def test_an_item_with_no_digest_entry_causes_no_filing(
    cloud: Backend, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = seed(cloud, 3)[1]
    task = make_task(cloud.records, run, "huge")
    make_attempt(cloud.records, task, 1)
    huge = evidence(run, "huge", 1, settled="0.5").model_copy(update={"ledger_nanos": 2**63})
    keep(cloud, huge)
    asked: list[Mapping[str, Mapping[tuple[str, str], bool]]] = []
    real = DigestedEvidence.file_flags

    def counting(
        self: DigestedEvidence, flags: Mapping[str, Mapping[tuple[str, str], bool]]
    ) -> None:
        asked.append(flags)
        real(self, flags)

    monkeypatch.setattr(DigestedEvidence, "file_flags", counting)
    lines: list[str] = []
    with (
        serve(make_app(cloud, idp, request_seconds=600, log_line=lines.append)) as url,
        serve(
            make_app(cloud, idp, request_seconds=600, log_line=lines.append, digests=False)
        ) as old,
    ):
        for _ in range(3):
            body = _get(url, idp, "/budget")
        assert body == _get(old, idp, "/budget")
        assert json.loads(body)["attempts"] > 48
        asked.clear()
        _get(url, idp, "/budget")
    assert asked == []


def test_an_unreadable_digest_costs_no_more_calls_than_reading_every_attempt(
    cloud: Backend, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    seed(cloud, 50)
    lines: list[str] = []

    def unreadable(self: DynamoDigests, run_id: str | None) -> Iterator[Any]:
        raise OSError("the table is away")

    monkeypatch.setattr(DynamoDigests, "_items", unreadable)
    with (
        serve(make_app(cloud, idp, request_seconds=600, log_line=lines.append)) as url,
        serve(
            make_app(cloud, idp, request_seconds=600, log_line=lines.append, digests=False)
        ) as old,
    ):
        digested = timed(lines, url, idp)
        before = timed(lines, old, idp)
    print(f"\nunreadable digest: {digested['ddb_calls']} calls; before: {before['ddb_calls']}")
    assert digested["ddb_calls"] <= before["ddb_calls"]


def test_two_requests_file_every_run_however_long_the_read_takes(
    cloud: Backend, idp: FakeIdp, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    runs = seed(cloud, 40)
    monkeypatch.setattr(evidence_digest, "WRITE_SECONDS", 0.3)
    client = s3_of(cloud).client

    def slow(**_: Any) -> None:
        time.sleep(0.02)

    client.meta.events.register("before-call.s3.GetObject", slow)
    lines: list[str] = []
    try:
        with serve(make_app(cloud, idp, request_seconds=600, log_line=lines.append)) as url:
            timed(lines, url, idp)
            filed = {key.split("#")[0] for key in stored(cloud)}
            assert filed >= {run for at, run in enumerate(runs) if at not in DAMAGED_RUNS}
            timed(lines, url, idp)
            assert timed(lines, url, idp)["ddb_calls"] == 2
    finally:
        client.meta.events.unregister("before-call.s3.GetObject", slow)

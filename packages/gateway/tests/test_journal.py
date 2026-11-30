"""The request journal: written before a request leaves, read back without trusting it."""

import json
from collections.abc import Iterator, Mapping
from datetime import timedelta
from typing import Any

import httpx
import pytest

from relay_gateway.admission import AttemptBinding, attempt_ids, attempt_scope
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import settled_nanos
from relay_gateway.fake_provider import COUNTED_TOKENS, USAGE, FakeUpstream
from relay_gateway.journal import Folded, JournaledLedger, fold, header
from relay_gateway.ledger import RequestState
from relay_gateway.serve import Limits, run_app, serving
from relay_gateway.usage import normalize

MODEL = "claude-sonnet-5-5"
SCOPE = attempt_scope("r1", "lean-proof", "lean-proof-1")
SCOPES = ("month:2026-11", "run:r1", "task:r1/lean-proof", SCOPE)
USD = 10**9


class Lines:
    """A journal held in a list. `refuse` names the events whose append raises."""

    def __init__(self, refuse: tuple[str, ...] = ()) -> None:
        self.entries: list[tuple[str, dict[str, Any], bool]] = []
        self.refuse = refuse
        self.at_append: list[RequestState | None] = []
        self.ledger: JournaledLedger | None = None

    def append(
        self, attempt_scope: str, entry: Mapping[str, Any], *, durable: bool = False
    ) -> None:
        if self.ledger is not None and "request" in entry:
            self.at_append.append(self.ledger.record(entry["request"]).state)
        if entry["event"] in self.refuse:
            raise OSError("the disk is full")
        self.entries.append((attempt_scope, dict(entry), durable))


def lines(*entries: dict[str, Any]) -> list[bytes]:
    return [(json.dumps(entry, separators=(",", ":")) + "\n").encode() for entry in entries]


OPEN = header(SCOPE, USD)


def sent(request: str, reserved: int) -> dict[str, Any]:
    return {"event": "sent", "request": request, "reserved": reserved}


def settled(request: str, nanos: int) -> dict[str, Any]:
    return {"event": "settled", "request": request, "nanos": nanos}


def unknown(request: str) -> dict[str, Any]:
    return {"event": "unknown", "request": request}


def test_a_header_alone_folds_to_nothing_spent() -> None:
    assert fold(lines(OPEN)) == Folded(SCOPE, USD, 0, 0, 0, 0)


def test_a_settled_request_counts_its_cost_and_holds_nothing() -> None:
    assert fold(lines(OPEN, sent("q1", 500), settled("q1", 120))) == Folded(
        SCOPE, USD, 120, 0, 1, 0
    )


def test_a_request_sent_and_never_settled_holds_its_reservation() -> None:
    folded = fold(lines(OPEN, sent("q1", 500), settled("q1", 120), sent("q2", 700)))
    assert folded == Folded(SCOPE, USD, 120, 700, 2, 1)


def test_an_unknown_request_holds_its_reservation() -> None:
    assert fold(lines(OPEN, sent("q1", 500), unknown("q1"))) == Folded(SCOPE, USD, 0, 500, 1, 1)


def test_an_unknown_request_that_settles_later_counts_its_cost() -> None:
    folded = fold(lines(OPEN, sent("q1", 500), unknown("q1"), settled("q1", 90)))
    assert folded == Folded(SCOPE, USD, 90, 0, 1, 0)


def test_a_repeated_settle_counts_once() -> None:
    folded = fold(lines(OPEN, sent("q1", 500), settled("q1", 120), settled("q1", 120)))
    assert folded == Folded(SCOPE, USD, 120, 0, 1, 0)


def test_a_repeated_settle_with_another_cost_is_damage() -> None:
    assert fold(lines(OPEN, sent("q1", 500), settled("q1", 120), settled("q1", 130))) is None


@pytest.mark.parametrize("cut", [1, 20, 46])
def test_a_torn_last_line_is_ignored(cut: int) -> None:
    whole = lines(OPEN, sent("q1", 500), settled("q1", 120), sent("q2", 700))
    torn = [*whole[:-1], whole[-1][:cut]]
    assert fold(torn) == Folded(SCOPE, USD, 120, 0, 1, 0)


def test_a_torn_settle_line_leaves_the_request_held() -> None:
    whole = lines(OPEN, sent("q1", 500), settled("q1", 120))
    assert fold([*whole[:-1], whole[-1][:-1]]) == Folded(SCOPE, USD, 0, 500, 1, 1)


def test_a_torn_header_is_damage() -> None:
    assert fold([lines(OPEN)[0][:10]]) is None
    assert fold([]) is None


@pytest.mark.parametrize(
    "middle",
    [
        b"not json\n",
        b"\n",
        b"[1]\n",
        lines({"event": "sent", "request": "q9"})[0],
        lines({"event": "sent", "request": "q9", "reserved": -1})[0],
        lines({"event": "refunded", "request": "q1"})[0],
        lines(settled("never-sent", 1))[0],
        lines(unknown("never-sent"))[0],
        lines(sent("q1", 500))[0],
        lines(OPEN)[0],
    ],
    ids=[
        "text",
        "blank",
        "array",
        "no-amount",
        "negative",
        "event",
        "settle",
        "unknown",
        "dup",
        "open",
    ],
)
def test_garbage_in_the_middle_is_damage(middle: bytes) -> None:
    head, *tail = lines(sent("q1", 500), settled("q1", 120))
    assert fold([lines(OPEN)[0], head, middle, *tail]) is None


@pytest.mark.parametrize(
    "first",
    [
        sent("q1", 5),
        header("month:2026-11", USD),
        header(SCOPE, -1),
        {"event": "open", "scope": SCOPE},
    ],
)
def test_a_journal_must_open_with_a_header_for_an_attempt(first: dict[str, Any]) -> None:
    assert fold(lines(first)) is None


def test_the_attempt_scope_gives_its_ids_back() -> None:
    assert attempt_ids(SCOPE) == ("r1", "lean-proof", "lean-proof-1")
    binding = AttemptBinding(
        run_id="run-0001",
        task_id="api",
        attempt_id="api-3",
        month="2026-11",
        model=MODEL,
        max_output_tokens=1,
    )
    assert attempt_ids(binding.attempt_scope) == ("run-0001", "api", "api-3")
    for bad in ("task:r1/api", "attempt:r1/api", "attempt:/api/a-1"):
        with pytest.raises(ValueError, match="not an attempt scope"):
            attempt_ids(bad)


def test_the_sent_line_is_written_durably_before_the_request_is_marked_sent() -> None:
    journal = Lines()
    ledger = JournaledLedger(dict.fromkeys(SCOPES, 10000), journal)
    journal.ledger = ledger
    ledger.reserve("q1", SCOPES, 3_000)
    ledger.mark_sent("q1")
    assert journal.at_append == [RequestState.RESERVED]
    assert journal.entries == [(SCOPE, sent("q1", 3_000), True)]
    assert ledger.record("q1").state is RequestState.SENT


def test_a_sent_line_that_cannot_be_written_leaves_the_request_unsent() -> None:
    journal = Lines(refuse=("sent",))
    ledger = JournaledLedger(dict.fromkeys(SCOPES, 10000), journal)
    ledger.reserve("q1", SCOPES, 3_000)
    with pytest.raises(OSError, match="disk is full"):
        ledger.mark_sent("q1")
    assert ledger.record("q1").state is RequestState.RESERVED
    ledger.release_unsent("q1")
    assert [ledger.allowance(scope).reserved for scope in SCOPES] == [0, 0, 0, 0]
    assert journal.entries == []


def test_settle_and_unknown_follow_the_change_and_are_not_durable() -> None:
    journal = Lines()
    ledger = JournaledLedger(dict.fromkeys(SCOPES, 10000), journal)
    ledger.reserve("q1", SCOPES, 1_000)
    ledger.mark_sent("q1")
    ledger.settle("q1", 400, "req-1")
    ledger.settle("q1", 400, "req-1")
    ledger.reserve("q2", SCOPES, 1_000)
    ledger.mark_unknown("q2", "never sent")
    ledger.reserve("q3", SCOPES, 1_000)
    ledger.mark_sent("q3")
    ledger.mark_unknown("q3", "timed out")
    ledger.mark_unknown("q3", "timed out")
    assert [
        (entry["event"], entry["request"], durable) for _, entry, durable in journal.entries
    ] == [
        ("sent", "q1", True),
        ("settled", "q1", False),
        ("sent", "q3", True),
        ("unknown", "q3", False),
    ]


def test_a_settle_line_that_cannot_be_written_does_not_fail_the_settle() -> None:
    journal = Lines(refuse=("settled", "unknown"))
    ledger = JournaledLedger(dict.fromkeys(SCOPES, 10000), journal)
    ledger.reserve("q1", SCOPES, 1_000)
    ledger.mark_sent("q1")
    record = ledger.settle("q1", 400, "req-1")
    assert (record.state, record.settled) == (RequestState.SETTLED, 400)
    ledger.reserve("q2", SCOPES, 1_000)
    ledger.mark_sent("q2")
    assert ledger.mark_unknown("q2", "timed out").state is RequestState.UNKNOWN
    folded = fold(lines(OPEN, *(entry for _, entry, _ in journal.entries)))
    assert folded == Folded(SCOPE, USD, 0, 1_000 + 1_000, 2, 2)


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeUpstream, str]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    fake = FakeUpstream()
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"


async def _count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


def _post(base_url: str, token: str) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/messages",
        json={"model": MODEL, "max_tokens": 1024, "messages": [{"role": "user", "content": "hi"}]},
        headers={"anthropic-version": "2023-06-01", "Authorization": f"Bearer {token}"},
        timeout=30,
    )


BINDING = AttemptBinding(
    run_id="r1",
    task_id="lean-proof",
    attempt_id="lean-proof-1",
    month="2026-11",
    model=MODEL,
    max_output_tokens=4_096,
)
LIMITS = Limits(attempt=USD, task=USD, run=5 * USD, month=20 * USD)


def test_a_request_whose_sent_line_cannot_be_written_never_reaches_the_provider(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    journal = Lines(refuse=("sent",))
    with serving(api_base=api_base, count_tokens=_count, journal=journal) as handle:
        token = handle.issue(BINDING, LIMITS, timedelta(minutes=5))
        assert _post(handle.base_url, token).status_code >= 500
        assert fake.sent() == []
        for scope in BINDING.scopes:
            allowance = handle.ledger.allowance(scope)
            assert (allowance.reserved, allowance.settled) == (0, 0)
        assert journal.entries == []


def test_a_request_is_journaled_as_sent_then_settled_through_the_real_proxy(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    journal = Lines()
    expected = settled_nanos(normalize(USAGE), load_catalog().price(MODEL))
    with serving(api_base=api_base, count_tokens=_count, journal=journal) as handle:
        journal.ledger = handle.ledger  # type: ignore[assignment]
        token = handle.issue(BINDING, LIMITS, timedelta(minutes=5))
        assert _post(handle.base_url, token).status_code == 200
        assert handle.drain(BINDING)
    assert len(fake.sent()) == 1
    assert journal.at_append[0] is RequestState.RESERVED
    events = [(scope, entry["event"], durable) for scope, entry, durable in journal.entries]
    assert events == [(SCOPE, "sent", True), (SCOPE, "settled", False)]
    (_, first, _), (_, second, _) = journal.entries
    assert first["reserved"] > expected
    assert second["nanos"] == expected
    assert set(first) == {"event", "request", "reserved"}
    assert set(second) == {"event", "request", "nanos"}
    folded = fold(lines(OPEN, first, second))
    assert folded == Folded(SCOPE, USD, expected, 0, 1, 0)


def test_a_settle_above_its_reservation_is_synced() -> None:
    journal = Lines()
    ledger = JournaledLedger(dict.fromkeys(SCOPES, 10000), journal)
    for name, cost in (("q1", 900), ("q2", 1_500)):
        ledger.reserve(name, SCOPES, 1_000)
        ledger.mark_sent(name)
        ledger.settle(name, cost, f"req-{name}")
    durable = {
        entry["request"]: sync for _, entry, sync in journal.entries if entry["event"] == "settled"
    }
    assert durable == {"q1": False, "q2": True}


@pytest.mark.parametrize(("cost", "level"), [(900, "WARNING"), (1_500, "ERROR")])
def test_a_settle_line_that_is_lost_is_logged_and_an_overshoot_loudly(
    cost: int, level: str, caplog: pytest.LogCaptureFixture
) -> None:
    journal = Lines(refuse=("settled",))
    ledger = JournaledLedger(dict.fromkeys(SCOPES, 10000), journal)
    ledger.reserve("q1", SCOPES, 1_000)
    ledger.mark_sent("q1")
    with caplog.at_level("WARNING", logger="relay_gateway"):
        ledger.settle("q1", cost, "req-1")
    (record,) = caplog.records
    assert record.levelname == level
    assert "q1" in record.getMessage()
    if level == "ERROR":
        assert "1500" in record.getMessage()
        assert "1000" in record.getMessage()

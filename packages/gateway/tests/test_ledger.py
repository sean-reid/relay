import contextlib
import random
import threading

import pytest

from relay_gateway.ledger import (
    InsufficientFundsError,
    LedgerError,
    MemoryLedger,
    RequestState,
    ScopeBusyError,
)

SCOPES = ("month:2026-11", "run:r1", "task:r1/lean-proof", "attempt:a1")


def _ledger(**overrides: int) -> MemoryLedger:
    limits = {
        "month:2026-11": 240_000,
        "run:r1": 16_000,
        "task:r1/lean-proof": 8_000,
        "attempt:a1": 8_000,
    }
    return MemoryLedger(limits | overrides)


def test_a_reservation_holds_funds_in_every_scope() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    assert [ledger.allowance(scope).available for scope in SCOPES] == [
        237_000,
        13_000,
        5_000,
        5_000,
    ]


def test_a_shortfall_in_one_scope_changes_nothing_anywhere() -> None:
    ledger = _ledger(**{"task:r1/lean-proof": 2_000})
    with pytest.raises(InsufficientFundsError) as caught:
        ledger.reserve("q1", SCOPES, 3_000)
    assert (caught.value.scope, caught.value.available) == ("task:r1/lean-proof", 2_000)
    assert all(ledger.allowance(scope).reserved == 0 for scope in SCOPES)
    with pytest.raises(LedgerError, match="no reservation"):
        ledger.mark_sent("q1")


def test_two_simultaneous_requests_cannot_spend_the_same_allowance() -> None:
    ledger = _ledger(**{"attempt:a1": 5_000})
    start = threading.Barrier(64)
    won: list[str] = []
    lost: list[str] = []

    def attempt(index: int) -> None:
        start.wait()
        try:
            ledger.reserve(f"q{index}", SCOPES, 3_000)
            won.append(f"q{index}")
        except InsufficientFundsError:
            lost.append(f"q{index}")

    threads = [threading.Thread(target=attempt, args=(index,)) for index in range(64)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert (len(won), len(lost)) == (1, 63)
    assert ledger.allowance("attempt:a1").reserved == 3_000
    assert ledger.allowance("month:2026-11").reserved == 3_000


def test_settlement_releases_the_unused_part_exactly_once() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    ledger.mark_sent("q1")
    first = ledger.settle("q1", 1_250, "req_abc")
    again = ledger.settle("q1", 1_250, "req_abc")
    assert first == again
    assert first.state is RequestState.SETTLED
    run = ledger.allowance("run:r1")
    assert (run.reserved, run.settled, run.available) == (0, 1_250, 14_750)


def test_a_second_settlement_with_different_facts_is_an_error() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    ledger.mark_sent("q1")
    ledger.settle("q1", 1_250, "req_abc")
    with pytest.raises(LedgerError, match="already settled"):
        ledger.settle("q1", 1_300, "req_abc")
    with pytest.raises(LedgerError, match="already settled"):
        ledger.settle("q1", 1_250, "req_other")
    assert ledger.allowance("run:r1").settled == 1_250


def test_a_client_retry_is_a_second_request_that_reserves_again() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    with pytest.raises(LedgerError, match="already has a reservation"):
        ledger.reserve("q1", SCOPES, 3_000)
    ledger.reserve("q1-retry", SCOPES, 3_000)
    assert ledger.allowance("attempt:a1").reserved == 6_000


def test_a_sent_request_with_no_final_usage_keeps_its_funds() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    ledger.mark_sent("q1")
    ledger.mark_unknown("q1", "stream closed after message_start")
    with pytest.raises(LedgerError, match="only an unsent request releases"):
        ledger.release_unsent("q1")
    assert ledger.allowance("run:r1").reserved == 3_000
    assert [record.request_id for record in ledger.unresolved("run:r1")] == ["q1"]

    ledger.settle("q1", 2_100, "req_found_in_billing")
    assert ledger.unresolved("run:r1") == ()
    assert ledger.allowance("run:r1").settled == 2_100


def test_a_process_that_died_before_saying_it_sent_is_unresolved_not_lost() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    ledger.mark_unknown("q1", "controller restarted between reserve and send")
    assert [record.request_id for record in ledger.unresolved("attempt:a1")] == ["q1"]
    assert ledger.in_flight("attempt:a1") == ()
    assert ledger.allowance("attempt:a1").reserved == 3_000


def test_one_provider_request_settles_one_record() -> None:
    ledger = _ledger()
    for request_id in ("q1", "q2"):
        ledger.reserve(request_id, SCOPES, 1_000)
        ledger.mark_sent(request_id)
    ledger.settle("q1", 800, "req_abc")
    with pytest.raises(LedgerError, match="already settled request q1"):
        ledger.settle("q2", 800, "req_abc")
    assert ledger.allowance("run:r1").settled == 800


def test_an_exclusive_scope_admits_one_request_at_a_time() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 1_000, exclusive_scope="attempt:a1")
    with pytest.raises(ScopeBusyError):
        ledger.reserve("q2", SCOPES, 1_000, exclusive_scope="attempt:a1")
    assert ledger.allowance("attempt:a1").reserved == 1_000


def test_unresolved_requests_can_exhaust_an_allowance() -> None:
    ledger = _ledger(**{"attempt:a1": 6_000})
    for request_id in ("q1", "q2"):
        ledger.reserve(request_id, SCOPES, 3_000)
        ledger.mark_sent(request_id)
        ledger.mark_unknown(request_id, "worker died mid-stream")
    with pytest.raises(InsufficientFundsError):
        ledger.reserve("q3", SCOPES, 1)


def test_only_a_request_that_never_left_can_be_released() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    released = ledger.release_unsent("q1")
    assert released.state is RequestState.RELEASED
    assert ledger.release_unsent("q1") == released
    assert ledger.allowance("run:r1").available == 16_000

    ledger.reserve("q2", SCOPES, 3_000)
    ledger.mark_sent("q2")
    with pytest.raises(LedgerError, match="only an unsent request releases"):
        ledger.release_unsent("q2")
    with pytest.raises(LedgerError, match="nothing to settle"):
        ledger.settle("q1", 10, "req_x")


def test_a_cost_above_its_reservation_is_recorded_in_full() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    ledger.mark_sent("q1")
    ledger.settle("q1", 3_400, "req_abc")
    attempt = ledger.allowance("attempt:a1")
    assert (attempt.reserved, attempt.settled) == (0, 3_400)


def test_an_approved_limit_change_keeps_what_was_spent() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 3_000)
    ledger.mark_sent("q1")
    ledger.settle("q1", 3_000, "req_abc")
    ledger.set_limit("run:r1", 25_000)
    run = ledger.allowance("run:r1")
    assert (run.limit, run.settled, run.available) == (25_000, 3_000, 22_000)


def test_reservations_name_known_distinct_scopes() -> None:
    ledger = _ledger()
    with pytest.raises(LedgerError, match="unknown budget scope"):
        ledger.reserve("q1", ("run:other",), 1)
    with pytest.raises(LedgerError, match="distinct scopes"):
        ledger.reserve("q1", ("run:r1", "run:r1"), 1)


def test_a_settlement_names_its_provider_request() -> None:
    ledger = _ledger()
    ledger.reserve("q1", SCOPES, 1_000)
    ledger.mark_sent("q1")
    with pytest.raises(LedgerError, match="provider request id"):
        ledger.settle("q1", 800, "")
    assert ledger.record("q1").state is RequestState.SENT


def test_a_seed_counts_earlier_spend_and_a_repeat_changes_nothing() -> None:
    ledger = _ledger()
    ledger.seed("run:r1", 10_000)
    ledger.seed("run:r1", 10_000)
    ledger.seed("run:r1", 4_000)
    assert ledger.allowance("run:r1").settled == 10_000
    assert ledger.allowance("run:r1").available == 6_000
    with pytest.raises(InsufficientFundsError) as caught:
        ledger.reserve("q1", SCOPES, 7_000)
    assert caught.value.scope == "run:r1"


def test_a_seeded_scope_takes_its_limit_later_and_negative_spend_is_refused() -> None:
    ledger = _ledger()
    ledger.seed("task:r1/new", 500)
    allowance = ledger.allowance("task:r1/new")
    assert (allowance.limit, allowance.settled) == (0, 500)
    ledger.set_limit("task:r1/new", 2_000)
    assert ledger.allowance("task:r1/new").available == 1_500
    with pytest.raises(LedgerError):
        ledger.seed("run:r1", -1)


def test_the_requests_in_flight_are_those_whose_record_says_reserved_or_sent() -> None:
    scopes = ("run", "task-a", "task-b")
    ledger = MemoryLedger(dict.fromkeys(scopes, 10_000))
    choose = random.Random(7)
    asked: list[str] = []
    for step in range(600):
        if not asked or choose.random() < 0.4:
            asked.append(f"r{step}")
            ledger.reserve(asked[-1], ("run", choose.choice(scopes[1:])), 1)
        else:
            request = choose.choice(asked)
            move = choose.choice(
                (
                    ledger.mark_sent,
                    ledger.release_unsent,
                    lambda r: ledger.mark_unknown(r, "lost"),
                    lambda r: ledger.settle(r, 1, f"p-{r}"),
                )
            )
            with contextlib.suppress(LedgerError):
                move(request)
        records = [ledger.record(request) for request in asked]
        for scope in scopes:
            assert ledger.in_flight(scope) == tuple(
                record
                for record in records
                if scope in record.scopes
                and record.state in (RequestState.RESERVED, RequestState.SENT)
            )
    assert {record.state for record in records} == set(RequestState)

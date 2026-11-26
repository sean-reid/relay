import threading

import pytest

from relay_gateway.admission import Admitter, AttemptBinding, RefusedError
from relay_gateway.cost import RequestTooLargeError
from relay_gateway.ledger import InsufficientFundsError, MemoryLedger, RequestState
from relay_gateway.pricing import PriceCatalog
from relay_gateway.usage import UnpricedUsageError

BINDING = AttemptBinding(
    run_id="r1",
    task_id="lean-proof",
    attempt_id="a1",
    month="2026-11",
    model="standard",
    max_output_tokens=16_000,
)
USAGE = {"input_tokens": 2_000, "cache_read_input_tokens": 30_000, "output_tokens": 1_500}


def _setup(
    catalog: PriceCatalog, attempt_limit: int = 8_000_000_000
) -> tuple[Admitter, MemoryLedger]:
    limits = dict.fromkeys(BINDING.scopes, 240_000_000_000) | {BINDING.attempt_scope: attempt_limit}
    ledger = MemoryLedger(limits)
    return Admitter(ledger, catalog), ledger


def test_admit_send_settle_leaves_only_the_real_cost(catalog: PriceCatalog) -> None:
    admitter, ledger = _setup(catalog)
    held = admitter.admit(BINDING, "q1", model="standard", prompt_tokens=32_000, max_tokens=16_000)
    assert held.reserved == 32_000 * 4_000 + 16_000 * 10_000
    ledger.mark_sent("q1")
    done = admitter.settle(
        BINDING, "q1", response_model="standard", usage=USAGE, provider_request_id="req_1"
    )
    expected = 2_000 * 2_000 + 30_000 * 100 + 1_500 * 10_000
    assert (done.record.state, done.record.settled, done.model_matches) == (
        RequestState.SETTLED,
        expected,
        True,
    )
    for scope in BINDING.scopes:
        allowance = ledger.allowance(scope)
        assert (allowance.reserved, allowance.settled) == (0, expected)


@pytest.mark.parametrize(
    ("model", "max_tokens", "reason"),
    [
        ("small", 1_000, "model"),
        ("standard", None, "output_ceiling"),
        ("standard", 16_001, "output_ceiling"),
    ],
)
def test_requests_outside_the_attempt_binding_are_refused(
    catalog: PriceCatalog, model: str, max_tokens: int | None, reason: str
) -> None:
    admitter, ledger = _setup(catalog)
    with pytest.raises(RefusedError) as caught:
        admitter.admit(BINDING, "q1", model=model, prompt_tokens=10, max_tokens=max_tokens)
    assert caught.value.reason == reason
    assert ledger.allowance(BINDING.attempt_scope).reserved == 0


def test_one_request_in_flight_per_attempt(catalog: PriceCatalog) -> None:
    admitter, ledger = _setup(catalog)
    admitter.admit(BINDING, "q1", model="standard", prompt_tokens=10, max_tokens=100)
    with pytest.raises(RefusedError, match="concurrent"):
        admitter.admit(BINDING, "q2", model="standard", prompt_tokens=10, max_tokens=100)
    ledger.mark_sent("q1")
    admitter.settle(BINDING, "q1", response_model="standard", usage=USAGE, provider_request_id="x")
    admitter.admit(BINDING, "q2", model="standard", prompt_tokens=10, max_tokens=100)


def test_cancellation_stops_new_admissions_but_open_requests_still_settle(
    catalog: PriceCatalog,
) -> None:
    admitter, ledger = _setup(catalog)
    admitter.admit(BINDING, "q1", model="standard", prompt_tokens=10, max_tokens=100)
    ledger.mark_sent("q1")
    admitter.revoke(BINDING.attempt_scope)
    done = admitter.settle(
        BINDING, "q1", response_model="standard", usage=USAGE, provider_request_id="x"
    )
    assert done.record.state is RequestState.SETTLED
    with pytest.raises(RefusedError, match="revoked"):
        admitter.admit(BINDING, "q2", model="standard", prompt_tokens=10, max_tokens=100)


def test_a_request_the_attempt_cannot_afford_is_refused_whole(catalog: PriceCatalog) -> None:
    admitter, ledger = _setup(catalog, attempt_limit=1_000_000)
    with pytest.raises(InsufficientFundsError) as caught:
        admitter.admit(BINDING, "q1", model="standard", prompt_tokens=32_000, max_tokens=16_000)
    assert caught.value.scope == BINDING.attempt_scope
    assert all(ledger.allowance(scope).reserved == 0 for scope in BINDING.scopes)


def test_a_request_too_large_for_the_model_holds_nothing(catalog: PriceCatalog) -> None:
    admitter, ledger = _setup(catalog)
    with pytest.raises(RequestTooLargeError):
        admitter.admit(BINDING, "q1", model="standard", prompt_tokens=999_000, max_tokens=16_000)
    assert ledger.in_flight(BINDING.attempt_scope) == ()


def test_a_different_answering_model_is_recorded_not_hidden(catalog: PriceCatalog) -> None:
    admitter, ledger = _setup(catalog)
    admitter.admit(BINDING, "q1", model="standard", prompt_tokens=10, max_tokens=100)
    ledger.mark_sent("q1")
    done = admitter.settle(
        BINDING, "q1", response_model="small", usage=USAGE, provider_request_id="x"
    )
    assert (done.requested_model, done.response_model, done.model_matches) == (
        "standard",
        "small",
        False,
    )
    assert done.record.settled == 2_000 * 2_000 + 30_000 * 100 + 1_500 * 10_000


def test_a_dearer_answering_model_is_charged_at_its_own_price(catalog: PriceCatalog) -> None:
    cheap = BINDING.model_copy(update={"model": "small"})
    admitter, ledger = _setup(catalog)
    admitter.admit(cheap, "q1", model="small", prompt_tokens=10, max_tokens=100)
    ledger.mark_sent("q1")
    done = admitter.settle(
        cheap, "q1", response_model="standard", usage=USAGE, provider_request_id="x"
    )
    assert done.record.settled == 2_000 * 2_000 + 30_000 * 100 + 1_500 * 10_000


def test_one_attempt_cannot_settle_another_attempts_request(catalog: PriceCatalog) -> None:
    admitter, ledger = _setup(catalog)
    admitter.admit(BINDING, "q1", model="standard", prompt_tokens=10, max_tokens=100)
    ledger.mark_sent("q1")
    other = BINDING.model_copy(update={"attempt_id": "a2"})
    with pytest.raises(RefusedError, match="another attempt"):
        admitter.settle(
            other, "q1", response_model="standard", usage=USAGE, provider_request_id="x"
        )
    assert ledger.record("q1").state is RequestState.SENT


def test_simultaneous_requests_on_one_attempt_admit_exactly_one(catalog: PriceCatalog) -> None:
    admitter, ledger = _setup(catalog)
    start = threading.Barrier(32)
    outcomes: list[str] = []

    def attempt(index: int) -> None:
        start.wait()
        try:
            admitter.admit(BINDING, f"q{index}", model="standard", prompt_tokens=10, max_tokens=100)
            outcomes.append("admitted")
        except RefusedError as refused:
            outcomes.append(refused.reason)

    threads = [threading.Thread(target=attempt, args=(index,)) for index in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["admitted"] + ["concurrent"] * 31
    assert len(ledger.in_flight(BINDING.attempt_scope)) == 1


def test_unpriced_usage_leaves_the_request_unknown_with_its_funds_held(
    catalog: PriceCatalog,
) -> None:
    cheap = BINDING.model_copy(update={"model": "small"})
    admitter, ledger = _setup(catalog)
    held = admitter.admit(cheap, "q1", model="small", prompt_tokens=10, max_tokens=100)
    ledger.mark_sent("q1")
    one_hour = {
        "cache_creation_input_tokens": 5,
        "cache_creation": {"ephemeral_1h_input_tokens": 5},
        "output_tokens": 1,
    }
    with pytest.raises(UnpricedUsageError):
        admitter.settle(
            cheap, "q1", response_model="small", usage=one_hour, provider_request_id="x"
        )
    assert ledger.record("q1").state is RequestState.UNKNOWN
    assert ledger.allowance(cheap.attempt_scope).reserved == held.reserved


def test_an_answering_model_that_cannot_price_the_usage_falls_back_to_the_pinned_price(
    catalog: PriceCatalog,
) -> None:
    admitter, ledger = _setup(catalog)
    admitter.admit(BINDING, "q1", model="standard", prompt_tokens=10, max_tokens=100)
    ledger.mark_sent("q1")
    one_hour = {
        "cache_creation_input_tokens": 5,
        "cache_creation": {"ephemeral_1h_input_tokens": 5},
        "output_tokens": 1,
    }
    done = admitter.settle(
        BINDING, "q1", response_model="small", usage=one_hour, provider_request_id="x"
    )
    assert done.record.settled == 5 * 4_000 + 10_000

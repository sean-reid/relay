"""A provider rate limit seen by the gateway lowers the slots admission offers."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from relay_controller.admission import Admission, Capacity, Cost
from relay_controller.sandbox_memory import GIB
from relay_controller.slot_ceiling import SlotCeiling
from relay_gateway.admission import AttemptBinding
from relay_gateway.fake_provider import COUNTED_TOKENS, FakeUpstream
from relay_gateway.serve import Limits, run_app, serving

MODEL = "claude-sonnet-5-5"
USD = 10**9
LIMITS = Limits(attempt=USD, task=USD, run=5 * USD, month=20 * USD)
LIGHT = Cost(2 * GIB, 1.0, GIB)
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


async def _count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeUpstream, str]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    fake = FakeUpstream()
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"


SPEND_CAP = {"error_code": "enforced_spend_limit_reached"}


def _ask(handle: Any, token: str) -> httpx.Response:
    return httpx.post(
        f"{handle.base_url}/v1/messages",
        json={"model": MODEL, "max_tokens": 1024, "messages": [{"role": "user", "content": "x"}]},
        headers={"anthropic-version": "2023-06-01", "Authorization": f"Bearer {token}"},
        timeout=60,
    )


def _binding() -> AttemptBinding:
    return AttemptBinding(
        run_id="r1",
        task_id="t1",
        attempt_id="a1",
        month="2026-11",
        model=MODEL,
        max_output_tokens=4_096,
    )


@pytest.mark.parametrize(
    "failing",
    [
        (429, "rate_limit_error", "spent", SPEND_CAP),
        (429, "invalid_request_error", "not a rate limit"),
    ],
)
def test_a_429_that_is_no_rate_limit_leaves_the_ceiling_alone(
    upstream: tuple[FakeUpstream, str], failing: tuple[Any, ...]
) -> None:
    fake, api_base = upstream
    ceiling = SlotCeiling(3)
    with serving(api_base=api_base, count_tokens=_count, on_rate_limit=ceiling.limited) as handle:
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        fake.failing = failing
        fake.failing_headers = {"retry-after": "1"}
        assert _ask(handle, token).status_code == 429
    assert ceiling.value == 3


def test_a_request_rate_limited_three_times_lowers_the_ceiling_once(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    ceiling = SlotCeiling(3)
    with serving(api_base=api_base, count_tokens=_count, on_rate_limit=ceiling.limited) as handle:
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        fake.failing = (429, "rate_limit_error", "Number of request tokens has exceeded.")
        fake.failures_left = 3
        fake.failing_headers = {"retry-after": "1"}
        assert _ask(handle, token).status_code == 200
        assert len(fake.sent()) == 4
    assert ceiling.value == 2


def test_a_rate_limit_with_a_retry_after_nobody_can_read_still_lowers_the_ceiling(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    ceiling = SlotCeiling(3)
    with serving(api_base=api_base, count_tokens=_count, on_rate_limit=ceiling.limited) as handle:
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        fake.failing = (429, "rate_limit_error", "Number of request tokens has exceeded.")
        fake.failing_headers = {"retry-after": "soon"}
        assert _ask(handle, token).status_code == 429
    assert ceiling.value == 2


def test_a_hook_that_raises_does_not_fail_the_request(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream

    def broken() -> None:
        raise RuntimeError("hook down")

    with serving(api_base=api_base, count_tokens=_count, on_rate_limit=broken) as handle:
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        fake.failing = (429, "rate_limit_error", "Number of request tokens has exceeded.")
        fake.failures_left = 1
        fake.failing_headers = {"retry-after": "1"}
        assert _ask(handle, token).status_code == 200


def test_a_rate_limit_the_request_waits_out_leaves_admission_one_slot_lower(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    ceiling = SlotCeiling(2)
    admission = Admission(
        lambda: Capacity(64 * GIB, 8.0, 100 * GIB, 2), ceiling=lambda: ceiling.value
    )
    assert admission.decide("b", LIGHT, {"a": LIGHT}, NOW) is None
    binding = AttemptBinding(
        run_id="r1",
        task_id="t1",
        attempt_id="a1",
        month="2026-11",
        model=MODEL,
        max_output_tokens=4_096,
    )
    with serving(api_base=api_base, count_tokens=_count, on_rate_limit=ceiling.limited) as handle:
        token = handle.issue(binding, LIMITS, timedelta(minutes=5))
        fake.failing = (429, "rate_limit_error", "Number of request tokens has exceeded.")
        fake.failures_left = 1
        fake.failing_headers = {"retry-after": "1"}
        response = httpx.post(
            f"{handle.base_url}/v1/messages",
            json={
                "model": MODEL,
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "x"}],
            },
            headers={"anthropic-version": "2023-06-01", "Authorization": f"Bearer {token}"},
            timeout=30,
        )
        assert response.status_code == 200, response.text
    assert ceiling.value == 1
    assert admission.decide("b", LIGHT, {"a": LIGHT}, NOW) is not None

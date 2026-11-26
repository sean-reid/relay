from typing import Any

import pytest
from pydantic import ValidationError

from relay_gateway.cost import RequestTooLargeError, reservation_nanos, settled_nanos
from relay_gateway.pricing import ModelPrice, PriceCatalog, UnknownModelError
from relay_gateway.usage import UnpricedUsageError, Usage, final_stream_usage, normalize


def _usage(**counts: int) -> Usage:
    base = {
        "uncached_input_tokens": 0,
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
    }
    return Usage(**(base | counts))


def test_each_token_class_is_priced_once(standard: ModelPrice) -> None:
    usage = normalize(
        {
            "input_tokens": 1_000,
            "cache_creation_input_tokens": 3_000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 2_000,
                "ephemeral_1h_input_tokens": 1_000,
            },
            "cache_read_input_tokens": 50_000,
            "output_tokens": 400,
        }
    )
    assert usage.prompt_tokens == 54_000
    expected = 1_000 * 2_000 + 2_000 * 2_500 + 1_000 * 4_000 + 50_000 * 100 + 400 * 10_000
    assert settled_nanos(usage, standard) == expected


def test_cache_creation_without_a_breakdown_is_five_minute_writes() -> None:
    usage = normalize({"input_tokens": 10, "cache_creation_input_tokens": 500, "output_tokens": 1})
    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (500, 0)


def test_a_breakdown_that_disagrees_with_its_total_is_refused() -> None:
    with pytest.raises(UnpricedUsageError, match="disagrees"):
        normalize(
            {
                "cache_creation_input_tokens": 500,
                "cache_creation": {"ephemeral_5m_input_tokens": 100},
            }
        )


def test_unpriced_usage_is_refused_not_dropped(small: ModelPrice) -> None:
    with pytest.raises(UnpricedUsageError, match="server tool use"):
        normalize({"input_tokens": 1, "server_tool_use": {"web_search_requests": 2}})
    normalize({"input_tokens": 1, "server_tool_use": {"web_search_requests": 0}})
    with pytest.raises(UnpricedUsageError, match="one-hour"):
        settled_nanos(_usage(cache_write_1h_tokens=1), small)
    with pytest.raises(UnpricedUsageError, match="not a token count"):
        normalize({"input_tokens": 1.5})


def test_the_long_prompt_tier_prices_the_whole_request(small: ModelPrice) -> None:
    at_limit = _usage(uncached_input_tokens=100_000, output_tokens=1_000)
    over = _usage(uncached_input_tokens=60_000, cache_read_tokens=40_001, output_tokens=1_000)
    assert settled_nanos(at_limit, small) == 100_000 * 100 + 1_000 * 500
    assert settled_nanos(over, small) == 60_000 * 500 + 40_001 * 50 + 1_000 * 2_500


def test_settlement_rounds_up_to_a_nanodollar(small: ModelPrice) -> None:
    assert settled_nanos(_usage(cache_read_tokens=1), small) == 10
    assert settled_nanos(_usage(), small) == 0


def test_a_reservation_is_never_below_any_outcome_it_covers(standard: ModelPrice) -> None:
    prompt, ceiling = 80_000, 16_000
    bound = reservation_nanos(prompt, ceiling, standard)
    assert bound == 80_000 * 4_000 + 16_000 * 10_000
    outcomes = [
        _usage(uncached_input_tokens=prompt, output_tokens=ceiling),
        _usage(cache_write_5m_tokens=prompt, output_tokens=ceiling),
        _usage(cache_read_tokens=prompt, output_tokens=ceiling),
        _usage(uncached_input_tokens=1, cache_write_5m_tokens=prompt - 1, output_tokens=3),
        _usage(cache_write_1h_tokens=prompt, output_tokens=ceiling),
    ]
    for usage in outcomes:
        assert settled_nanos(usage, standard) <= bound


def test_a_tier_crossing_overruns_only_by_the_uncounted_tokens(
    small: ModelPrice,
) -> None:
    bound = reservation_nanos(100_000, 1_000, small)
    assert bound == 100_000 * 625 + 1_000 * 2_500
    crossed = _usage(cache_write_5m_tokens=100_001, output_tokens=1_000)
    assert settled_nanos(crossed, small) - bound == 625
    assert reservation_nanos(100_001, 1_000, small) == 100_001 * 625 + 1_000 * 2_500


def test_a_request_that_cannot_fit_is_refused_before_it_is_priced(small: ModelPrice) -> None:
    with pytest.raises(RequestTooLargeError, match="output tokens exceeds"):
        reservation_nanos(10, 128_001, small)
    with pytest.raises(RequestTooLargeError, match="context"):
        reservation_nanos(900_000, 128_000, small)
    with pytest.raises(ValueError, match="positive output ceiling"):
        reservation_nanos(10, 0, small)


def test_an_unlisted_model_has_no_price(catalog: PriceCatalog) -> None:
    with pytest.raises(UnknownModelError, match="test-1"):
        catalog.price("another")


def test_tiers_must_end_unbounded_and_ascend(catalog: PriceCatalog) -> None:
    data = catalog.model_dump(mode="json")
    data["models"][0]["tiers"][1]["max_prompt_tokens"] = 200_000
    with pytest.raises(ValidationError, match="no prompt limit"):
        PriceCatalog.model_validate(data)
    data = catalog.model_dump(mode="json")
    data["models"][0]["tiers"].insert(
        0, data["models"][0]["tiers"][0] | {"max_prompt_tokens": 200_000}
    )
    with pytest.raises(ValidationError, match="ascend"):
        PriceCatalog.model_validate(data)


START: dict[str, Any] = {
    "type": "message_start",
    "message": {
        "usage": {
            "input_tokens": 12,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 900,
            "output_tokens": 1,
        }
    },
}
DELTA: dict[str, Any] = {"type": "message_delta", "usage": {"output_tokens": 250}}


def test_stream_usage_is_cumulative_not_additive() -> None:
    events: list[dict[str, Any]] = [
        START,
        {"type": "content_block_delta"},
        {"type": "message_delta", "usage": {"output_tokens": 90}},
        DELTA,
    ]
    usage = final_stream_usage(events)
    assert usage is not None
    assert (usage.uncached_input_tokens, usage.cache_read_tokens, usage.output_tokens) == (
        12,
        900,
        250,
    )


def test_replayed_stream_events_change_nothing() -> None:
    assert final_stream_usage([START, DELTA]) == final_stream_usage([START, START, DELTA, DELTA])


def test_a_stream_that_ends_early_has_no_final_usage() -> None:
    assert final_stream_usage([START, {"type": "content_block_delta"}]) is None
    assert final_stream_usage([]) is None


def test_a_delta_with_a_new_cache_total_replaces_the_old_breakdown() -> None:
    start: dict[str, Any] = {
        "type": "message_start",
        "message": {
            "usage": {
                "input_tokens": 5,
                "cache_creation_input_tokens": 100,
                "cache_creation": {"ephemeral_5m_input_tokens": 100},
            }
        },
    }
    delta: dict[str, Any] = {
        "type": "message_delta",
        "usage": {"cache_creation_input_tokens": 140, "output_tokens": 9},
    }
    usage = final_stream_usage([start, delta])
    assert usage is not None
    assert (usage.cache_write_5m_tokens, usage.output_tokens) == (140, 9)


def test_a_new_cache_total_cannot_erase_reported_one_hour_writes() -> None:
    start: dict[str, Any] = {
        "type": "message_start",
        "message": {
            "usage": {
                "cache_creation_input_tokens": 100,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 40,
                    "ephemeral_1h_input_tokens": 60,
                },
            }
        },
    }
    delta: dict[str, Any] = {
        "type": "message_delta",
        "usage": {"cache_creation_input_tokens": 140, "output_tokens": 9},
    }
    with pytest.raises(UnpricedUsageError, match="disagrees"):
        final_stream_usage([start, delta])


# Usage objects as the provider returned them on 2026-11-25, ids removed.
LIVE_CACHE_WRITE: dict[str, Any] = {
    "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 4508},
    "cache_creation_input_tokens": 4508,
    "cache_read_input_tokens": 0,
    "inference_geo": "global",
    "input_tokens": 16,
    "output_tokens": 4,
    "output_tokens_details": {"thinking_tokens": 0},
    "server_tool_use": None,
    "service_tier": "standard",
    "speed": "standard",
}
LIVE_STREAM_START: dict[str, Any] = {
    "type": "message_start",
    "message": {
        "usage": {
            "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 0},
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 4508,
            "inference_geo": "global",
            "input_tokens": 16,
            "output_tokens": 4,
            "output_tokens_details": None,
            "server_tool_use": None,
            "service_tier": "standard",
            "speed": "standard",
        }
    },
}
LIVE_STREAM_DELTA: dict[str, Any] = {
    "type": "message_delta",
    "usage": {
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 4508,
        "input_tokens": 16,
        "output_tokens": 4,
        "output_tokens_details": {"thinking_tokens": 0},
        "server_tool_use": None,
    },
}


def test_real_usage_objects_normalize(small: ModelPrice) -> None:
    write = normalize(LIVE_CACHE_WRITE)
    assert (write.uncached_input_tokens, write.cache_write_5m_tokens, write.prompt_tokens) == (
        16,
        4508,
        4524,
    )
    assert settled_nanos(write, small) == 16 * 100 + 4508 * 125 + 4 * 500
    read = final_stream_usage([LIVE_STREAM_START, LIVE_STREAM_DELTA])
    assert read is not None
    assert (read.cache_read_tokens, read.output_tokens) == (4508, 4)
    assert settled_nanos(read, small) == 16 * 100 + 4508 * 10 + 4 * 500


def test_a_stream_total_agrees_with_one_hour_writes_reported_at_the_start() -> None:
    start: dict[str, Any] = {
        "type": "message_start",
        "message": {
            "usage": {
                "cache_creation_input_tokens": 60,
                "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 60},
            }
        },
    }
    delta: dict[str, Any] = {
        "type": "message_delta",
        "usage": {"cache_creation_input_tokens": 60, "output_tokens": 2},
    }
    usage = final_stream_usage([start, delta])
    assert usage is not None
    assert usage.cache_write_1h_tokens == 60


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("speed", "fast"),
        ("service_tier", "priority"),
        ("service_tier", "batch"),
        ("inference_geo", "us"),
    ],
)
def test_premium_modes_are_unpriced(field: str, value: str) -> None:
    with pytest.raises(UnpricedUsageError, match=field):
        normalize(LIVE_CACHE_WRITE | {field: value})

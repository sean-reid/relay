from decimal import Decimal

import pytest

from relay_domain.catalog import CURRENT, load_catalog
from relay_domain.cost import reservation_nanos, settled_nanos
from relay_domain.usage import UnpricedUsageError, Usage


def _usage(**counts: int) -> Usage:
    base = {
        "uncached_input_tokens": 0,
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
    }
    return Usage(**(base | counts))


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-haiku-5-5", ("0.10", "0.50", "0.125", "0.01")),
        ("claude-sonnet-5-5", ("2", "10", "2.50", "0.10")),
        ("claude-sonnet-5-6", ("2", "10", "2.50", "0.10")),
        ("claude-opus-5-6", ("4", "20", "5", "0.20")),
        ("claude-opus-5-5", ("4", "20", "5", "0.20")),
        ("claude-fable-5-2", ("8", "40", "10", "0.20")),
    ],
)
def test_reference_rates(model: str, expected: tuple[str, str, str, str]) -> None:
    rates = load_catalog().price(model).tiers[0].rates
    actual = (rates.input, rates.output, rates.cache_write_5m, rates.cache_read)
    assert actual == tuple(Decimal(value) for value in expected)


def test_the_small_model_costs_five_times_as_much_past_100k_prompt_tokens() -> None:
    haiku = load_catalog().price("claude-haiku-5-5")
    short = _usage(uncached_input_tokens=100_000, output_tokens=1_000_000)
    long = _usage(uncached_input_tokens=100_001, output_tokens=1_000_000)
    assert settled_nanos(short, haiku) == 10_000_000 + 500_000_000
    assert settled_nanos(long, haiku) == 50_000_500 + 2_500_000_000


def test_a_million_output_tokens_costs_the_listed_price() -> None:
    catalog = load_catalog()
    for model, dollars in [
        ("claude-sonnet-5-5", 10),
        ("claude-sonnet-5-6", 10),
        ("claude-opus-5-5", 20),
        ("claude-opus-5-6", 20),
        ("claude-fable-5-2", 40),
    ]:
        assert (
            settled_nanos(_usage(output_tokens=1_000_000), catalog.price(model)) == dollars * 10**9
        )


def test_one_hour_cache_writes_are_unpriced_in_the_initial_profile() -> None:
    for price in load_catalog().models:
        with pytest.raises(UnpricedUsageError):
            settled_nanos(_usage(cache_write_1h_tokens=1), price)


def test_a_full_context_request_on_the_dearest_model_has_a_finite_bound() -> None:
    fable = load_catalog().price("claude-fable-5-2")
    assert reservation_nanos(872_000, 128_000, fable) == 872_000 * 10_000 + 128_000 * 40_000


def test_the_file_and_its_declared_version_agree() -> None:
    assert load_catalog().version == CURRENT
    with pytest.raises(FileNotFoundError):
        load_catalog("1999-01-01")

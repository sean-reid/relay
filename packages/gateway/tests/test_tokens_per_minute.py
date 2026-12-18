"""The most tokens an attempt had settled in any 60 seconds, from the gateway's own record."""

from datetime import UTC, datetime, timedelta
from typing import Any

from relay_domain.catalog import load_catalog
from relay_gateway.ledger import MemoryLedger
from relay_gateway.runtime import Gateway

START = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


async def _count(body: Any, betas: tuple[str, ...]) -> int:
    return 0


def _settled(gateway: Gateway, now: list[datetime], at: float, tokens: int) -> None:
    now[0] = START + timedelta(seconds=at)
    gateway.record("settled", "a1", "r", input_tokens=tokens - 10, output_tokens=10)


def test_the_busiest_minute_is_kept_not_the_average() -> None:
    now = [START]
    gateway = Gateway(
        catalog=load_catalog(), ledger=MemoryLedger({}), count_tokens=_count, clock=lambda: now[0]
    )
    for at, tokens in [(0, 100), (30, 200), (59, 300), (60, 50), (200, 40)]:
        _settled(gateway, now, at, tokens)
    assert gateway.peak_tokens_per_minute("a1") == 600
    assert gateway.peak_tokens_per_minute("other") is None

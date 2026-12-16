"""The one request `--mutate-reference` makes per task, sent to a stand-in for the provider's
Messages API: what it asks, what it costs, and what it refuses to send."""

import json
from decimal import Decimal
from typing import Any

import pytest

from relay_controller.mutate_prompt import ProposalError, SpendCapError
from relay_controller.vet_attack import CannotTryError
from relay_domain.catalog import load_catalog
from relay_domain.cost import reservation_nanos, settled_nanos
from relay_domain.money import from_nanos
from relay_domain.usage import normalize
from relay_gateway.fake_provider import USAGE, FakeUpstream
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_worker.mutation_proposer import proposer

MODEL = "claude-opus-5-5"
EDITS = [{"file": "src/a.py", "old": "1", "new": "2", "rule": "A value is one."}]


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROVIDER_KEY_ENV, "not-a-real-key")


def answering(fake: FakeUpstream, text: str) -> None:
    fake.responder = lambda body: [{"type": "text", "text": text}]


def test_it_asks_once_with_no_tools_and_settles_the_cost_from_the_usage(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, base = upstream
    fake.requests.clear()
    answering(fake, json.dumps(EDITS))
    with proposer(MODEL, base) as propose:
        reply = propose("system words", "the brief", limit_usd=Decimal("1.00"), seconds=60)
    assert json.loads(reply.text) == EDITS
    price = load_catalog().price(MODEL)
    assert reply.spent == from_nanos(settled_nanos(normalize(USAGE), price))
    (sent,) = fake.sent()
    body: dict[str, Any] = sent["body"]
    assert body["model"] == MODEL
    assert body["system"] == "system words"
    assert body["messages"] == [{"role": "user", "content": "the brief"}]
    assert "tools" not in body
    assert "not-a-real-key" in " ".join(sent["headers"].values())
    assert (
        from_nanos(reservation_nanos(len("system wordsthe brief") // 2, body["max_tokens"], price))
        <= 1
    )


def test_the_output_ceiling_shrinks_to_fit_the_cap(upstream: tuple[FakeUpstream, str]) -> None:
    fake, base = upstream
    fake.requests.clear()
    answering(fake, "[]")
    with proposer(MODEL, base) as propose:
        propose("s", "p", limit_usd=Decimal("0.05"), seconds=60)
    ceiling = fake.sent()[0]["body"]["max_tokens"]
    assert 1024 <= ceiling < 16000
    price = load_catalog().price(MODEL)
    assert from_nanos(reservation_nanos(1, ceiling, price)) <= Decimal("0.05")


def test_a_request_that_cannot_fit_the_cap_is_never_sent(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, base = upstream
    fake.requests.clear()
    with proposer(MODEL, base) as propose, pytest.raises(SpendCapError):
        propose("s", "word " * 100000, limit_usd=Decimal("0.05"), seconds=60)
    assert fake.sent() == []


def test_a_refusal_by_the_provider_is_a_failed_proposal(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, base = upstream
    fake.failing = (400, "invalid_request_error", "bad request")
    try:
        with proposer(MODEL, base) as propose, pytest.raises(ProposalError, match="bad request"):
            propose("s", "p", limit_usd=Decimal("1"), seconds=60)
    finally:
        fake.failing = None


def test_without_a_key_or_a_priced_model_it_cannot_start(
    monkeypatch: pytest.MonkeyPatch, upstream: tuple[FakeUpstream, str]
) -> None:
    _, base = upstream
    with (
        pytest.raises(CannotTryError, match="not in price catalog"),
        proposer("no-such-model", base),
    ):
        pass
    monkeypatch.delenv(PROVIDER_KEY_ENV)
    with pytest.raises(CannotTryError, match=PROVIDER_KEY_ENV), proposer(MODEL, base):
        pass

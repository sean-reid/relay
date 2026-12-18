from typing import Any

import pytest

from relay_broker import handler
from relay_broker.decide import HOURLY_LIMIT, PER_RUN_SECONDS
from relay_store.dynamo_broker import BrokerCounters, Counters, Slot

World = Any


@pytest.fixture
def start(
    world: World, monkeypatch: pytest.MonkeyPatch, dynamodb_endpoint: str, s3_endpoint: str
) -> Any:
    monkeypatch.setattr(handler, "dynamodb_client", lambda endpoint: world.records.client)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "relay-test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "relay-test-secret")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def build(limit: str | None) -> Any:
        environment = {
            "RELAY_TABLE_NAME": world.records.table_name,
            "RELAY_INPUTS_BUCKET": world.inputs.bucket,
            "RELAY_BROKER_REPOSITORIES_PARAMETER": "/relay/config/broker_repositories",
            "RELAY_GITHUB_APP_KEY_PARAMETER": "/relay/secrets/github-app-key",
            "RELAY_GITHUB_APP_ID_PARAMETER": "/relay/secrets/github-app-id",
            "RELAY_GITHUB_API": world.github.url,
            "RELAY_AWS_ENDPOINT_DYNAMODB": dynamodb_endpoint,
            "RELAY_AWS_ENDPOINT_S3": s3_endpoint,
        }
        if limit is not None:
            environment["RELAY_BROKER_HOURLY_LIMIT"] = limit
        built = handler.build(environment, world.ssm_client)
        built._clock = world.github.clock.wall
        monkeypatch.setattr(handler, "_broker", built)
        return built

    return build


def spend(world: World, count: int) -> None:
    counters = BrokerCounters(world.records)
    now = int(world.github.clock.wall())
    for number in range(count):
        taken = counters.reserve(f"filler-{number}", now, PER_RUN_SECONDS, 60, 3600)
        assert isinstance(taken, Slot)


def ask(world: World, run: Any = None) -> dict[str, str]:
    run = run or world.publishing()
    return handler.handle({"run_id": run.run_id}, None)


@pytest.mark.parametrize("limit", ["1", "3", "25", "60"])
def test_the_limit_the_owner_set_is_where_the_hour_closes(
    world: World, start: Any, limit: str
) -> None:
    start(limit)
    spend(world, int(limit) - 1)
    run = world.publishing()
    assert "token" in ask(world, run)
    world.github.clock.advance(PER_RUN_SECONDS + 1)
    assert ask(world, run) == {"refused": "hourly_limit"}


def test_a_raised_limit_hands_out_tokens_past_the_default(world: World, start: Any) -> None:
    start("20")
    spend(world, HOURLY_LIMIT)
    assert "token" in ask(world)


def test_a_lowered_limit_refuses_below_the_default(world: World, start: Any) -> None:
    start("2")
    spend(world, 2)
    assert ask(world) == {"refused": "hourly_limit"}
    assert world.github.minted == []


def test_the_reservation_holds_the_same_figure_when_the_decision_read_a_stale_hour(
    world: World, start: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = start("3")
    spend(world, 3)
    monkeypatch.setattr(built._counters, "read", lambda run_id: Counters(None, ()))
    assert ask(world) == {"refused": "hourly_limit"}
    assert world.github.minted == []


def test_the_reservation_lets_a_raised_limit_through_when_the_decision_read_a_stale_hour(
    world: World, start: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = start("12")
    spend(world, 11)
    monkeypatch.setattr(built._counters, "read", lambda run_id: Counters(None, ()))
    run = world.publishing()
    assert "token" in ask(world, run)
    world.github.clock.advance(PER_RUN_SECONDS + 1)
    assert ask(world, run) == {"refused": "hourly_limit"}


def test_unset_means_the_default(world: World, start: Any) -> None:
    start(None)
    spend(world, HOURLY_LIMIT - 1)
    run = world.publishing()
    assert "token" in ask(world, run)
    world.github.clock.advance(PER_RUN_SECONDS + 1)
    assert ask(world, run) == {"refused": "hourly_limit"}


@pytest.mark.parametrize(
    "value",
    ["", " ", "0", "-1", "61", "1000", "5.5", "1e1", "ten", "10 ", "+12", "\uff12\uff10", "0x10"],
)
def test_a_bad_value_does_not_raise_the_limit_and_is_logged_once(
    world: World, start: Any, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    caplog.set_level("INFO", logger="relay_broker")
    start(value)
    spend(world, HOURLY_LIMIT)
    run = world.publishing()
    assert ask(world, run) == {"refused": "hourly_limit"}
    assert ask(world, run) == {"refused": "hourly_limit"}
    ignored = [r for r in caplog.records if r.getMessage() == "hourly limit setting ignored"]
    assert len(ignored) == 1

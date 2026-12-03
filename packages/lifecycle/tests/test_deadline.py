"""A tick has one deadline, and every call, whichever is slow, ends inside it."""

import socket
import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import BotoCoreError

import relay_lifecycle.deadline as deadline
import relay_lifecycle.handler as handler
from records_fixture import T0
from relay_lifecycle.aws import clients
from relay_lifecycle.deadline import TickDeadlineError, refuse_late_call
from relay_store.budget import request_budget
from relay_store.errors import StoreError
from rig_fixture import Rig

TICK = 1.0
LAUNCHED = T0 + timedelta(hours=1)


@pytest.fixture
def short_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deadline, "TICK_SECONDS", TICK)
    monkeypatch.setattr(handler, "HOLD_BACK_SECONDS", 0.2)
    monkeypatch.setattr(handler, "MIN_STORE_SECONDS", 0.1)
    monkeypatch.setattr(handler, "STORE_SECONDS", 0.5)


def stall(client: Any, operation: str, seconds: float) -> None:
    """Make `operation` of `client` take `seconds` before the call is made."""
    client.meta.events.register(
        f"before-parameter-build.*.{operation}", lambda **_: time.sleep(seconds)
    )


@pytest.fixture
def hung_endpoint() -> Iterator[str]:
    """A server that accepts a connection and never answers."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()


def test_a_call_ends_by_the_time_left_and_not_by_the_clients_read_timeout(
    hung_endpoint: str,
) -> None:
    client = boto3.session.Session().client(
        "ssm",
        endpoint_url=hung_endpoint,
        region_name="us-east-1",
        aws_access_key_id="fakeaccesskey",
        aws_secret_access_key="fakesecretkey",
        config=Config(connect_timeout=1, read_timeout=30, retries={"total_max_attempts": 1}),
    )
    client.meta.events.register("before-call.*.*", refuse_late_call)
    began = time.monotonic()
    with request_budget(0.6), pytest.raises(BotoCoreError):
        client.get_parameter(Name="x")
    assert time.monotonic() - began < 3


def test_a_call_with_no_time_left_is_not_made() -> None:
    with request_budget(0.05), pytest.raises(TickDeadlineError):
        refuse_late_call(context={})


def test_the_function_clients_refuse_a_call_once_the_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fakeaccesskey")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fakesecretkey")
    made = clients()
    with request_budget(0.0):
        with pytest.raises(TickDeadlineError):
            made.parameter("x")
        with pytest.raises(TickDeadlineError):
            made.instance("i-0123456789abcdef0")
        with pytest.raises(TickDeadlineError):
            made.notify("arn:aws:sns:us-east-1:123456789012:t", "x")


def stopped_with_work(rig: Rig) -> None:
    rig.submit()
    rig.parameters()
    rig.instance("stopped", LAUNCHED)
    rig.start_accepted()


@pytest.mark.parametrize(
    ("client", "operation"),
    [("ssm", "GetParameter"), ("ec2", "DescribeInstances")],
)
def test_a_slow_read_before_the_decision_starts_nothing_and_fails_the_tick(
    rig: Rig, short_tick: None, client: str, operation: str
) -> None:
    stopped_with_work(rig)
    stall(getattr(rig, client), operation, TICK + 0.2)
    with pytest.raises(TickDeadlineError):
        rig.tick()
    assert "StartInstances" not in rig.operations
    assert rig.messages() == []
    assert rig.store.lifecycle.read() is None


def test_a_slow_second_parameter_leaves_no_time_for_the_store_and_starts_nothing(
    rig: Rig, short_tick: None
) -> None:
    stopped_with_work(rig)
    reads = {"count": 0}

    def second(**_: object) -> None:
        reads["count"] += 1
        if reads["count"] == 2:
            time.sleep(TICK - 0.1)

    rig.ssm.meta.events.register("before-parameter-build.*.GetParameter", second)
    with pytest.raises(TickDeadlineError):
        rig.tick()
    assert "StartInstances" not in rig.operations
    assert not {"Query", "GetItem"} & set(rig.operations)


def test_a_slow_start_is_cut_off_and_raised_with_the_facts_logged(
    rig: Rig, short_tick: None, caplog: pytest.LogCaptureFixture
) -> None:
    stopped_with_work(rig)
    stall(rig.ec2, "StartInstances", TICK)
    caplog.set_level("INFO", logger="relay_lifecycle")
    with pytest.raises(TickDeadlineError):
        rig.tick()
    assert any('"started": false' in record.getMessage() for record in caplog.records)
    assert rig.messages() == []
    assert rig.store.lifecycle.read() is None


def test_a_slow_publish_is_raised_and_leaves_no_record_so_the_next_tick_repeats_it(
    rig: Rig, short_tick: None
) -> None:
    rig.parameters()
    rig.instance("terminated", LAUNCHED)
    rig.message()
    stall(rig.sns, "Publish", TICK)
    with pytest.raises(TickDeadlineError):
        rig.tick()
    assert rig.store.lifecycle.read() is None


def test_a_slow_store_is_bounded_by_its_window_and_the_machine_starts(
    rig: Rig, short_tick: None
) -> None:
    stopped_with_work(rig)
    rig.store.records.client.meta.events.register(  # type: ignore[attr-defined]
        "before-call.dynamodb.*", lambda **_: time.sleep(0.3)
    )
    began = time.monotonic()
    with pytest.raises(StoreError):
        rig.tick()
    assert time.monotonic() - began < TICK + 0.5
    assert "StartInstances" in rig.operations

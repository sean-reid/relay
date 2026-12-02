"""relay-worker loop tells the owner's phone: the question, the month's limit, and the command's setup."""

import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import (
    SMALL_ROUTES,
    backend_of,
    mid_machine,
    mid_submitter,
)
from loop_harness import Machine
from pushover_server import Server
from pushover_server import pushover as pushover
from recording_channel import RecordingChannel
from scripted import REPORT

import relay_worker.main as worker_main
from relay_controller.channels import PushoverChannel
from relay_controller.messages import Kind, compose, month_key
from relay_domain.outbox import DeliveryState
from relay_domain.states import RunState
from relay_store.local import LocalStore

QUESTION = {
    "kind": "conflict",
    "text": "The check wants reach and the brief wants none. Which wins?",
    "choices": ["The check", "The brief"],
}
BLOCKED = REPORT | {"status": "blocked", "summary": "the check and the brief disagree"}
BASE = "the dashboard address is https, or http on this machine"
MONTH = date(2026, 11, 1)
NOW = datetime(2026, 11, 10, tzinfo=UTC)
VARIABLES = ("PUSHOVER_API_TOKEN", "PUSHOVER_USER_KEY", "RELAY_DASHBOARD_URL")


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


@pytest.fixture(autouse=True)
def unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)


def command(store: LocalStore) -> list[str]:
    return ["loop", "--once", "--store", str(store.root), "--month-limit-usd", "5"]


def test_a_run_that_needs_an_answer_is_told_once_through_the_channel(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    run_id = mid_submitter(tmp_path, store)("small")
    machine.report = BLOCKED | {"questions": [QUESTION]}
    channel = RecordingChannel()
    machine.run(month_limit_usd=Decimal("50"), routes=SMALL_ROUTES, channel=channel)
    assert machine.store.run(run_id).state is RunState.NEEDS_INPUT
    machine.run(month_limit_usd=Decimal("50"), routes=SMALL_ROUTES, channel=channel)
    (message,) = channel.sent
    (question,) = [q for q in store.questions(run_id) if q.pending]
    assert message.kind is Kind.QUESTION
    assert message.key == f"question/{run_id}/{question.attempt_id}"
    delivery = backend_of(machine).outbox.get(message.key)
    assert delivery is not None
    assert delivery.state is DeliveryState.SENT


def test_without_a_channel_nothing_is_written_to_the_outbox(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    run_id = mid_submitter(tmp_path, store)("small")
    machine.report = BLOCKED | {"questions": [QUESTION]}
    machine.run(month_limit_usd=Decimal("50"), routes=SMALL_ROUTES)
    assert machine.store.run(run_id).state is RunState.NEEDS_INPUT
    assert not (store.root / "outbox").exists()


def test_a_bad_dashboard_address_is_refused_before_the_worker_lock_is_taken(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_DASHBOARD_URL", "http://relay.example")

    def opened(*args: object) -> None:
        pytest.fail("the backend was opened before the dashboard address was checked")

    monkeypatch.setattr(worker_main, "open_backend", opened)
    assert worker_main.main(command(store)) == 2
    assert capsys.readouterr().err.strip().splitlines() == [BASE]
    assert not (store.root / "worker.lock").exists()
    assert not (store.root / "loop").exists()


def test_the_command_builds_the_channel_from_the_environment(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "app-token")
    monkeypatch.setenv("PUSHOVER_USER_KEY", "user-key")
    monkeypatch.setenv("RELAY_DASHBOARD_URL", "https://relay.example")
    seen: dict[str, Any] = {}

    def stopped(backend: object, **options: Any) -> int:
        seen.update(options)
        return 0

    monkeypatch.setattr(worker_main, "work_loop", stopped)
    assert worker_main.main(command(store)) == 0
    assert isinstance(seen["channel"], PushoverChannel)


def test_a_real_send_leaves_neither_credential_in_output_or_logs(
    pushover: Server, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    channel = PushoverChannel(
        "app-token-secret",
        "user-key-secret",
        base_url=pushover.base_url,
        dashboard="https://relay.example",
    )
    channel.send(compose(Kind.MONTH_LIMIT, month_key(MONTH), month=MONTH, at=NOW))
    assert len(pushover.seen) == 1
    shown = capfd.readouterr()
    everything = shown.out + shown.err + caplog.text + repr(channel)
    assert "token-secret" not in everything
    assert "key-secret" not in everything


def test_without_the_variables_the_command_passes_no_channel_and_prints_nothing(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def stopped(backend: object, **options: Any) -> int:
        seen.update(options)
        return 0

    monkeypatch.setattr(worker_main, "work_loop", stopped)
    assert worker_main.main(command(store)) == 0
    assert seen["channel"] is None
    shown = capsys.readouterr()
    assert (shown.out, shown.err) == ("", "")


def test_the_help_for_loop_names_the_three_variables(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        worker_main.main(["loop", "--help"])
    assert stop.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    for name in VARIABLES:
        assert name in text

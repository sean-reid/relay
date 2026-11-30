"""relay-worker loop tells the owner's phone: the question, the month's limit, and the command's setup."""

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
from recording_channel import RecordingChannel

import relay_worker.main as worker_main
from relay_controller.channels import PushoverChannel
from relay_controller.messages import Kind
from relay_domain.outbox import DeliveryState
from relay_domain.states import RunState
from relay_store.local import LocalStore

BASE = "the dashboard address is https, or http on this machine"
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
    run_id = mid_submitter(tmp_path, store)("small", "0.015")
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
    run_id = mid_submitter(tmp_path, store)("small", "0.015")
    machine.run(month_limit_usd=Decimal("50"), routes=SMALL_ROUTES)
    assert machine.store.run(run_id).state is RunState.NEEDS_INPUT
    assert not (store.root / "outbox").exists()


def test_a_bad_dashboard_address_is_refused_before_the_worker_lock_is_taken(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_DASHBOARD_URL", "http://relay.example")
    assert worker_main.main(command(store)) == 2
    assert capsys.readouterr().err.strip().splitlines() == [BASE]
    assert not (store.root / "worker.lock").exists()
    assert not (store.root / "loop").exists()


def test_the_command_builds_the_channel_from_the_environment_and_never_shows_it(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "app-token-secret")
    monkeypatch.setenv("PUSHOVER_USER_KEY", "user-key-secret")
    monkeypatch.setenv("RELAY_DASHBOARD_URL", "https://relay.example")
    seen: dict[str, Any] = {}

    def stopped(backend: object, **options: Any) -> int:
        seen.update(options)
        return 0

    monkeypatch.setattr(worker_main, "work_loop", stopped)
    assert worker_main.main(command(store)) == 0
    assert isinstance(seen["channel"], PushoverChannel)
    shown = capsys.readouterr()
    assert "secret" not in shown.out + shown.err + repr(seen["channel"])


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

"""`relay-controller watch` as the owner runs it: exit codes, the channel, and the signals."""

import os
import signal
import threading
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pushover_server import Server
from pushover_server import pushover as pushover
from watch_support import beat_fields, write_beat

import relay_controller.channel_factory as channel_factory
from relay_controller.channels import PushoverChannel, pushover_from_environment
from relay_controller.loop_main import STOPS
from relay_controller.main import main
from relay_controller.watching import Finding, Watcher

BASE = "the dashboard address is https, or http on this machine"
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PUSHOVER_API_TOKEN", "PUSHOVER_USER_KEY", "RELAY_DASHBOARD_URL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    root.mkdir()
    return root


def watch(store: Path, *more: str) -> int:
    return main(["watch", "--store", str(store), *more])


def now() -> str:
    return datetime.now(UTC).isoformat()


def test_no_heartbeat_is_a_loop_that_never_started(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert watch(store, "--once") == 0
    assert capsys.readouterr().err.strip() == "loop never started"
    assert not (store / "loop").exists()


def test_a_fresh_heartbeat_from_another_machine_is_running(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_beat(store, at=now(), host="other-mac", pid=1)
    assert watch(store, "--once") == 0
    assert capsys.readouterr().err.strip() == "loop running"


def test_a_heartbeat_past_its_limit_is_stopped_and_without_a_channel_sends_nothing(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_beat(store, at=LONG_AGO.isoformat(), host="other-mac")
    assert watch(store, "--once") == 1
    err = capsys.readouterr().err
    assert "loop stopped: silent past its own limit" in err
    assert "nothing was sent" in err
    assert not (store / "outbox").exists()


def test_a_file_that_is_not_a_heartbeat_exits_two_on_stderr(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (store / "loop").mkdir()
    (store / "loop" / "heartbeat.json").write_text(
        '{"at": "' + beat_fields()["at"] + '", "pid": 1}'
    )
    assert watch(store, "--once") == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "loop unreadable: the heartbeat file is not a heartbeat" in captured.err


@pytest.mark.parametrize(
    "address", ["http://relay.example", "ftp://relay.example", "https://u:p@relay.example"]
)
def test_a_bad_dashboard_address_is_refused_in_one_line(
    store: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    address: str,
) -> None:
    monkeypatch.setenv("RELAY_DASHBOARD_URL", address)
    assert watch(store, "--once") == 2
    assert capsys.readouterr().err.strip().splitlines() == [BASE]


def aimed_at(pushover: Server) -> object:
    def build(env: Mapping[str, str]) -> PushoverChannel | None:
        if pushover_from_environment(env) is None:
            return None
        return PushoverChannel(
            env["PUSHOVER_API_TOKEN"],
            env["PUSHOVER_USER_KEY"],
            base_url=pushover.base_url,
            dashboard=env.get("RELAY_DASHBOARD_URL"),
        )

    return build


def test_a_stopped_loop_reaches_pushover_once_however_often_the_command_runs(
    store: Path, monkeypatch: pytest.MonkeyPatch, pushover: Server
) -> None:
    monkeypatch.setenv("PUSHOVER_API_TOKEN", "app-token")
    monkeypatch.setenv("PUSHOVER_USER_KEY", "user-key")
    monkeypatch.setenv("RELAY_DASHBOARD_URL", "https://relay.example/app")
    monkeypatch.setattr(channel_factory, "pushover_from_environment", aimed_at(pushover))
    write_beat(store, at=LONG_AGO.isoformat(), host="other-mac")
    assert [watch(store, "--once") for _ in range(3)] == [1, 1, 1]
    (seen,) = pushover.seen
    assert seen.form["title"] == "Relay has stopped"
    assert seen.form["priority"] == "1"
    assert seen.form["url"] == "https://relay.example/app/"
    assert (store / "outbox").is_dir()
    write_beat(store, at=now(), host="other-mac")
    assert watch(store, "--once") == 0
    assert len(pushover.seen) == 1


def test_the_interval_must_be_more_than_zero(store: Path) -> None:
    with pytest.raises(SystemExit) as stop:
        watch(store, "--interval", "0")
    assert stop.value.code == 2


def test_sigterm_ends_the_watcher_cleanly_and_restores_the_handlers(store: Path) -> None:
    before = {number: signal.getsignal(number) for number in STOPS}
    timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM))
    timer.start()
    try:
        assert watch(store, "--interval", "30") == 0
    finally:
        timer.cancel()
    assert {number: signal.getsignal(number) for number in STOPS} == before


def test_an_interrupt_through_a_pass_still_restores_the_handlers(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = {number: signal.getsignal(number) for number in STOPS}

    def interrupt(self: Watcher) -> Finding:
        raise KeyboardInterrupt

    monkeypatch.setattr(Watcher, "check", interrupt)
    assert watch(store, "--interval", "30") == 130
    assert {number: signal.getsignal(number) for number in STOPS} == before


def test_an_interrupt_under_once_exits_130_without_a_traceback(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupt(self: Watcher) -> Finding:
        raise KeyboardInterrupt

    monkeypatch.setattr(Watcher, "check", interrupt)
    assert watch(store, "--once") == 130
    assert "Traceback" not in capsys.readouterr().err


def test_a_second_signal_ends_the_watcher_with_130_and_the_handlers_are_restored(
    store: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {number: signal.getsignal(number) for number in STOPS}

    def twice(self: Watcher) -> Finding:
        os.kill(os.getpid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGINT)
        raise AssertionError("the second signal raises through before this")

    monkeypatch.setattr(Watcher, "check", twice)
    assert watch(store, "--interval", "30") == 130
    assert "Traceback" not in capsys.readouterr().err
    assert {number: signal.getsignal(number) for number in STOPS} == before


def test_a_loop_stopped_on_request_exits_zero_with_one_line_and_sends_nothing(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_beat(store, at=LONG_AGO.isoformat(), host="other-mac", stopped=True)
    assert watch(store, "--once") == 0
    assert capsys.readouterr().err.strip() == "loop stopped on request"
    assert not (store / "outbox").exists()


def test_a_pid_too_large_for_the_system_is_unreadable_not_stopped(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_beat(store, pid=2**40)
    assert watch(store, "--once") == 2
    assert "Traceback" not in capsys.readouterr().err


def test_the_loop_keeps_judging_until_signalled(
    store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_beat(store, at=(datetime.now(UTC) - timedelta(days=1)).isoformat(), host="other-mac")
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM))
    timer.start()
    try:
        assert watch(store, "--interval", "0.1") == 0
    finally:
        timer.cancel()
    assert capsys.readouterr().err.count("loop stopped") == 1


def test_the_help_names_the_variables_and_the_exit_codes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["watch", "--help"])
    assert stop.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    for word in ("PUSHOVER_API_TOKEN", "PUSHOVER_USER_KEY", "RELAY_DASHBOARD_URL", "--once"):
        assert word in text

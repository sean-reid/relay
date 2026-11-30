"""The watcher's verdicts, its once-only announcement, and its patience with a sleeping machine."""

import json
import os
import subprocess
import sys
from datetime import timedelta
from typing import Any

import pytest
from watch_support import HOST, INTERVAL, NOW, Station, beat_fields, station, tree, write_beat

from relay_controller.channels import ChannelError
from relay_controller.messages import loop_key
from relay_controller.watching import Verdict, alive
from relay_domain.outbox import DeliveryState

HOUR = 3600

VERDICTS = [
    ("a fresh heartbeat", {"at": NOW.isoformat()}, 5, Verdict.RUNNING),
    (
        "a carry two hours in with three allowed",
        {"limit_seconds": 3 * HOUR},
        2 * HOUR,
        Verdict.RUNNING,
    ),
    ("a carry past its limit", {"limit_seconds": 3 * HOUR}, 3 * HOUR + 1, Verdict.STOPPED),
    (
        "an idle loop before its wake and margin",
        {"limit_seconds": 15 + 600, "sleeping_until": NOW.isoformat()},
        500,
        Verdict.RUNNING,
    ),
    (
        "an idle loop after its wake and margin",
        {"limit_seconds": 15 + 600, "sleeping_until": NOW.isoformat()},
        616,
        Verdict.STOPPED,
    ),
    ("a dead pid on this host, fresh", {"pid": 31337}, 1, Verdict.STOPPED),
    ("a live pid past its limit", {"limit_seconds": 600}, 601, Verdict.STOPPED),
    (
        "another host's pid that means nothing here",
        {"host": "other-mac", "pid": 31337},
        1,
        Verdict.RUNNING,
    ),
    ("another host past its limit", {"host": "other-mac", "pid": 31337}, 601, Verdict.STOPPED),
]

UNREADABLE = [
    ("truncated", '{"at": "2026-11-25T13:00:'),
    ("empty", ""),
    ("an array", "[]"),
    ("a string pid", json.dumps(beat_fields(pid="x"))),
    ("no limit", json.dumps(beat_fields(limit_seconds=None))),
    ("a zero limit", json.dumps(beat_fields(limit_seconds=0))),
    ("a time without a zone", json.dumps(beat_fields(at="2026-11-25T13:00:00"))),
]


@pytest.fixture
def post(tmp_path_factory: pytest.TempPathFactory) -> Station:
    return station(tmp_path_factory.mktemp("watch"))


@pytest.mark.parametrize(
    ("name", "fields", "age", "verdict"), VERDICTS, ids=[v[0] for v in VERDICTS]
)
def test_the_verdict_over_a_heartbeat(
    post: Station, name: str, fields: dict[str, Any], age: float, verdict: Verdict
) -> None:
    write_beat(post.root, **fields)
    post.clocks.advance(age)
    assert post.watcher().check().verdict is verdict
    assert len(post.channel.sent) == (1 if verdict is Verdict.STOPPED else 0)


def test_no_file_is_a_loop_that_never_started_and_nothing_is_said(post: Station) -> None:
    before = tree(post.root)
    found = post.watcher().check()
    assert found.verdict is Verdict.NEVER_STARTED
    assert post.channel.sent == []
    assert tree(post.root) == before


@pytest.mark.parametrize(("name", "text"), UNREADABLE, ids=[u[0] for u in UNREADABLE])
def test_a_file_that_is_not_a_heartbeat_is_unreadable_and_not_announced(
    post: Station, name: str, text: str
) -> None:
    path = post.root / "loop" / "heartbeat.json"
    path.parent.mkdir()
    path.write_text(text)
    post.clocks.advance(10 * HOUR)
    found = post.watcher().check()
    assert found.verdict is Verdict.UNREADABLE
    assert post.channel.sent == []


def test_a_heartbeat_that_is_a_directory_is_unreadable(post: Station) -> None:
    (post.root / "loop" / "heartbeat.json").mkdir(parents=True)
    assert post.watcher().check().verdict is Verdict.UNREADABLE


def test_one_stopped_loop_is_announced_once_across_ten_passes_and_a_restart(post: Station) -> None:
    write_beat(post.root)
    post.clocks.advance(601)
    watcher = post.watcher()
    for _ in range(10):
        assert watcher.check().verdict is Verdict.STOPPED
        post.clocks.advance(INTERVAL)
    for _ in range(3):
        assert post.watcher().check().verdict is Verdict.STOPPED
        post.clocks.advance(INTERVAL)
    (message,) = post.channel.sent
    assert message.key == loop_key(NOW)
    delivery = post.backend.outbox.get(str(loop_key(NOW)))
    assert delivery is not None
    assert (delivery.kind, delivery.state) == ("loop_stopped", DeliveryState.SENT)


def test_a_loop_that_starts_and_stops_again_is_announced_again(post: Station) -> None:
    write_beat(post.root)
    post.clocks.advance(601)
    watcher = post.watcher()
    assert watcher.check().verdict is Verdict.STOPPED
    started = post.clocks.now
    write_beat(post.root, at=started.isoformat())
    post.clocks.advance(5)
    assert watcher.check().verdict is Verdict.RUNNING
    post.clocks.advance(601)
    assert watcher.check().verdict is Verdict.STOPPED
    assert [message.key for message in post.channel.sent] == [loop_key(NOW), loop_key(started)]


def test_a_carry_through_the_machines_sleep_is_running_and_silent_past_its_limit_awake_is_stopped(
    post: Station,
) -> None:
    write_beat(post.root, limit_seconds=3 * HOUR, step="carry")
    post.clocks.advance(HOUR)
    watcher = post.watcher()
    assert watcher.check().verdict is Verdict.RUNNING
    post.clocks.suspend(5 * HOUR)
    assert watcher.check().verdict is Verdict.RUNNING
    post.clocks.advance(HOUR)
    assert watcher.check().verdict is Verdict.RUNNING
    assert post.channel.sent == []
    post.clocks.advance(HOUR + 1)
    assert watcher.check().verdict is Verdict.STOPPED
    assert len(post.channel.sent) == 1


def test_a_sleep_before_the_heartbeat_was_written_is_not_taken_off_its_age(post: Station) -> None:
    watcher = post.watcher()
    watcher.check()
    post.clocks.suspend(5 * HOUR)
    watcher.check()
    write_beat(post.root, at=post.clocks.now.isoformat(), limit_seconds=600)
    post.clocks.advance(601)
    assert watcher.check().verdict is Verdict.STOPPED


def test_a_dead_pid_is_stopped_at_once_after_the_machine_slept(post: Station) -> None:
    write_beat(post.root, limit_seconds=3 * HOUR)
    watcher = post.watcher()
    watcher.check()
    post.clocks.suspend(5 * HOUR)
    post.alive.clear()
    assert watcher.check().verdict is Verdict.STOPPED
    assert len(post.channel.sent) == 1


def test_a_new_watcher_holds_its_first_verdict_by_age_for_one_interval(post: Station) -> None:
    write_beat(post.root)
    post.clocks.advance(601)
    watcher = post.watcher(settle=True)
    assert watcher.check().verdict is Verdict.DEFERRED
    assert post.channel.sent == []
    post.clocks.advance(INTERVAL)
    assert watcher.check().verdict is Verdict.STOPPED
    assert len(post.channel.sent) == 1


def test_a_new_watcher_does_not_hold_the_verdict_of_a_dead_pid(post: Station) -> None:
    write_beat(post.root, pid=31337)
    assert post.watcher(settle=True).check().verdict is Verdict.STOPPED
    assert len(post.channel.sent) == 1


def test_a_long_pass_that_the_monotonic_clock_saw_too_is_not_a_sleep(post: Station) -> None:
    write_beat(post.root, limit_seconds=600)
    watcher = post.watcher()
    assert watcher.check().verdict is Verdict.RUNNING
    post.clocks.advance(3 * HOUR)
    assert watcher.check().verdict is Verdict.STOPPED
    assert len(post.channel.sent) == 1


def test_a_failed_send_is_recorded_as_failed_and_tried_again_after_the_wait(
    post: Station,
) -> None:
    post.channel.failures.append(ChannelError("Pushover could not be reached"))
    write_beat(post.root)
    post.clocks.advance(601)
    watcher = post.watcher()
    assert watcher.check().verdict is Verdict.STOPPED
    key = str(loop_key(NOW))
    failed = post.backend.outbox.get(key)
    assert failed is not None
    assert (failed.state, failed.error, failed.tries) == (DeliveryState.FAILED, "ChannelError", 1)
    post.clocks.advance(30)
    watcher.check()
    assert post.channel.sent == []
    post.clocks.advance(31)
    watcher.check()
    (message,) = post.channel.sent
    assert message.key == loop_key(NOW)
    sent = post.backend.outbox.get(key)
    assert sent is not None
    assert (sent.state, sent.tries) == (DeliveryState.SENT, 2)


def test_a_restarted_watcher_finishes_what_a_failed_send_left_open(post: Station) -> None:
    post.channel.failures.append(ChannelError("Pushover could not be reached"))
    write_beat(post.root)
    post.clocks.advance(601)
    post.watcher().check()
    post.clocks.advance(61)
    post.watcher().check()
    assert len(post.channel.sent) == 1


def test_the_message_is_the_fixed_sentence_and_nothing_from_the_file_reaches_it(
    post: Station,
) -> None:
    secret = "ghs_secret/../token"
    write_beat(post.root, last=f"carry {secret}", run=secret, host=HOST, step=secret)
    post.clocks.advance(601)
    post.watcher().check()
    (message,) = post.channel.sent
    assert message.title == "The loop stopped"
    assert message.body == "The loop is not running. Runs wait until it is started again."
    assert message.link == "/"
    assert message.urgent
    assert secret not in repr(message)
    assert not any(secret in line for line in post.said)


def test_with_no_channel_the_verdict_is_all_there_is(post: Station) -> None:
    write_beat(post.root)
    post.clocks.advance(601)
    before = tree(post.root)
    assert post.watcher(channel=False).check().verdict is Verdict.STOPPED
    assert tree(post.root) == before


def test_a_stopped_loop_changes_nothing_in_the_store_but_its_outbox_record(post: Station) -> None:
    write_beat(post.root)
    post.clocks.advance(601)
    beat = (post.root / "loop" / "heartbeat.json").read_bytes()
    before = tree(post.root)
    post.watcher().check()
    added = tree(post.root) - before
    assert added
    assert all(name.startswith("outbox") for name in added)
    assert (post.root / "loop" / "heartbeat.json").read_bytes() == beat


def test_a_finding_reads_as_a_line(post: Station) -> None:
    write_beat(post.root, pid=31337)
    assert str(post.watcher().check()) == "loop stopped: its process is gone"


def test_a_process_is_alive_here_if_it_exists_and_gone_once_it_has_exited() -> None:
    assert alive(os.getpid())
    child = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    child.wait()
    assert not alive(child.pid)


def test_the_idle_window_uses_the_files_own_numbers_not_the_watchers_interval(
    post: Station,
) -> None:
    write_beat(
        post.root, limit_seconds=15 + 600, sleeping_until=(NOW + timedelta(seconds=15)).isoformat()
    )
    watcher = post.watcher()
    for _ in range(10):
        post.clocks.advance(INTERVAL)
        assert watcher.check().verdict is Verdict.RUNNING
    post.clocks.advance(INTERVAL)
    assert watcher.check().verdict is Verdict.STOPPED

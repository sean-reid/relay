"""A short disk reaches the owner's phone once for each episode of it."""

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from disk_support import Disk, install
from loop_cycles import MIDMONTH, cycles, mid_machine, mid_submitter
from loop_harness import Machine
from pushover_server import Server
from pushover_server import pushover as pushover
from recording_channel import RecordingChannel
from scripted import ScriptedSandbox

from relay_controller.channels import ChannelError, PushoverChannel
from relay_controller.disk_episode import SETTLED, DiskEpisode
from relay_controller.messages import Kind, Message
from relay_controller.scratch_watch import DiskShortError
from relay_domain import notice
from relay_domain.phone import Notice
from relay_store.local import LocalStore

ROOM = 0.5
FULL = 0.01
TITLE = "The worker's disk is nearly full"
BODY = (
    "Relay stopped work because the disk ran short, and holds it while under a fifth is free. "
    "Free space on the worker. On AWS, "
    "grow its disk with: relay cloud update --worker-volume-gb N. From a clone, put uv run first."
)


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Disk:
    return install(monkeypatch, tmp_path / "data", Disk(ROOM))


@pytest.fixture
def submit(tmp_path: Path, store: LocalStore) -> Callable[..., str]:
    return mid_submitter(tmp_path, store)


def started(machine: Machine) -> RecordingChannel:
    """A channel the loop has already run with, so its cutover is behind what follows."""
    channel = RecordingChannel()
    cycles(machine, 1, channel=channel)
    return channel


def told(channel: RecordingChannel) -> list[Message]:
    return [message for message in channel.sent if message.kind is Kind.DISK_SHORT]


def stopped_short(machine: Machine, times: int, unattributed: bool) -> None:
    """The next `times` attempts are stopped for a short disk whose room is back at once."""
    left = [times]

    def behave(tree: Path, out: Path) -> int | None:
        if left[0]:
            left[0] -= 1
            raise DiskShortError("no space left on device", unattributed)
        return machine._behave(tree, out)

    machine.sandbox = ScriptedSandbox(behave)


def test_a_full_disk_is_told_once_in_fixed_words_however_long_it_lasts(
    machine: Machine, disk: Disk, submit: Callable[..., str]
) -> None:
    channel = started(machine)
    run_id = submit("secret")
    disk.free = FULL

    def later(number: int) -> None:
        if number == 5:
            machine.clock.jump(timedelta(hours=13))

    cycles(machine, 12, later, channel=channel)
    (message,) = told(channel)
    assert (message.title, message.body) == (TITLE, BODY)
    assert (message.link, message.urgent) == ("/", True)
    assert run_id[:8] not in message.title + message.body
    notice.check_publishable(Notice(message.title, message.body, message.urgent))


def test_a_flap_adds_nothing_and_a_hold_after_the_disk_recovered_is_told_again(
    machine: Machine, disk: Disk, submit: Callable[..., str]
) -> None:
    channel = started(machine)
    submit("one")
    disk.free = FULL
    seen: dict[str, int] = {}

    def each(number: int) -> None:
        if number == 4:
            disk.free = ROOM
        if number == 8:
            submit("two")
            disk.free = FULL
        if number == 12:
            seen["after the flap"] = len(told(channel))
            disk.free = ROOM
        if number == 16:
            machine.clock.jump(SETTLED)
        if number == 18:
            submit("three")
            disk.free = FULL

    cycles(machine, 24, each, channel=channel)
    assert seen == {"after the flap": 1}
    first, second = told(channel)
    assert first.key != second.key


def test_room_seen_once_does_not_end_an_episode_the_disk_fell_back_into(
    machine: Machine, disk: Disk, submit: Callable[..., str]
) -> None:
    channel = started(machine)
    submit("one")
    disk.free = FULL

    def each(number: int) -> None:
        if number == 4:
            disk.free = ROOM
        if number == 8:
            disk.free = 0.1
        if number == 10:
            machine.clock.jump(SETTLED)
        if number == 12:
            submit("two")
            disk.free = FULL

    cycles(machine, 18, each, channel=channel)
    assert len(told(channel)) == 1


def test_a_worker_that_restarts_in_a_hold_sends_nothing_more(
    machine: Machine, disk: Disk, submit: Callable[..., str]
) -> None:
    channel = started(machine)
    submit("one")
    disk.free = FULL
    cycles(machine, 4, channel=channel)
    machine.clock.jump(timedelta(hours=2))
    cycles(machine, 4, channel=channel)
    assert len(told(channel)) == 1


def test_a_notice_that_failed_before_a_restart_is_sent_after_it(
    machine: Machine, disk: Disk, submit: Callable[..., str]
) -> None:
    channel = started(machine)
    submit("one")
    disk.free = FULL
    cycles(machine, 1, channel=RecordingChannel([ChannelError("away")]))
    machine.clock.jump(timedelta(minutes=5))
    cycles(machine, 4, channel=channel)
    assert len(told(channel)) == 1


def test_a_stop_no_container_accounts_for_is_told_even_with_the_room_back(
    machine: Machine, disk: Disk, submit: Callable[..., str]
) -> None:
    channel = started(machine)
    submit("one")
    stopped_short(machine, 3, unattributed=True)
    cycles(machine, 30, channel=channel)
    assert len(told(channel)) == 1


def test_a_stop_one_container_accounts_for_is_not_told_while_there_is_room(
    machine: Machine, disk: Disk, submit: Callable[..., str]
) -> None:
    channel = started(machine)
    submit("one")
    stopped_short(machine, 1, unattributed=False)
    cycles(machine, 10, channel=channel)
    assert told(channel) == []


def test_the_message_reaches_pushover_urgent(
    machine: Machine, disk: Disk, submit: Callable[..., str], pushover: Server
) -> None:
    channel = PushoverChannel(
        "app-token", "user-key", base_url=pushover.base_url, dashboard="https://relay.example/app"
    )
    cycles(machine, 1, channel=channel)
    submit("one")
    disk.free = FULL
    cycles(machine, 4, channel=channel)
    (seen,) = [each for each in pushover.seen if each.form["title"] == TITLE]
    assert (seen.form["message"], seen.form["priority"]) == (BODY, "1")
    assert seen.form["url"] == "https://relay.example/app/"


def test_the_episode_is_written_over_in_place_so_a_full_disk_takes_it(tmp_path: Path) -> None:
    episode = DiskEpisode(tmp_path, lambda: MIDMONTH)
    made = (tmp_path / "loop" / "disk-episode.json").stat()
    episode.short()
    written = (tmp_path / "loop" / "disk-episode.json").stat()
    assert (written.st_ino, written.st_size) == (made.st_ino, made.st_size)
    assert DiskEpisode(tmp_path, lambda: MIDMONTH).began() == MIDMONTH


def test_an_episode_that_cannot_be_written_holds_in_memory_and_is_written_later(
    tmp_path: Path,
) -> None:
    now: list[datetime] = [MIDMONTH]
    blocker = tmp_path / "loop"
    blocker.write_text("")
    episode = DiskEpisode(tmp_path, lambda: now[0])
    episode.short()
    assert episode.began() == MIDMONTH
    blocker.unlink()
    now[0] += timedelta(minutes=1)
    episode.low()
    assert DiskEpisode(tmp_path, lambda: now[0]).began() == MIDMONTH

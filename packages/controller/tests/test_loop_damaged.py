"""A run whose stored record or manifest cannot be read: when the loop parks it and what it says."""

import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from idle_support import Exit, elapsed
from loop_support import Shop
from recording_channel import RecordingChannel
from slice_support import OWNER

from records_fixture import make_task
from relay_controller.damage import (
    CONTROL_REASON,
    DAMAGED,
    KEPT_REASON,
    NEWER_REASON,
    RECORD_REASON,
    UNREADABLE_REASON,
    Damage,
)
from relay_controller.idling import IDLE
from relay_controller.loop_control import Owner
from relay_controller.notices import Notice
from relay_controller.parking import unparked_work
from relay_controller.workspace import Workspace
from relay_domain.control import Wanted
from relay_domain.lifecycle import Parked, Why
from relay_domain.manifest import RunManifest
from relay_domain.states import RunState

MINUTE = 60.0


@pytest.fixture
def exit_(shop: Shop) -> Exit:
    found = Exit(shop)
    found.after = MINUTE
    return found


def told(shop: Shop, reason: str) -> list[str]:
    return [notice.run_id for notice in shop.heard.notices if notice.reason == reason]


def record_file(shop: Shop, run_id: str) -> Path:
    return shop.backend.scratch.run_directory(run_id) / "run.json"


def manifest_file(shop: Shop, run_id: str) -> Path:
    revision = shop.records.run(run_id).input_revision
    path = shop.backend.scratch.root / "inputs" / revision / "manifest.json"
    path.chmod(0o644)
    return path


def control_file(shop: Shop, run_id: str) -> Path:
    return shop.backend.scratch.run_directory(run_id) / "control.json"


def newer(shop: Shop, run_id: str) -> str:
    """Make the run's manifest name a field this release lacks; returns the good text."""
    path = manifest_file(shop, run_id)
    good = path.read_text()
    path.write_text(json.dumps({**json.loads(good), "from_a_newer_release": True}))
    return good


def parked_keys(channel: RecordingChannel, prefix: str) -> list[str]:
    return [message.key for message in channel.sent if message.key.startswith(prefix + "/")]


def test_a_record_that_cannot_be_read_is_work_for_29_minutes_and_parked_after_30(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    record_file(shop, run_id).write_text("{")
    channel = RecordingChannel()
    assert exit_.loop(stop=lambda: elapsed(shop) >= 29 * MINUTE, channel=channel) == 0
    assert exit_.left == []
    assert told(shop, RECORD_REASON) == []
    assert exit_.loop(channel=channel) == IDLE
    (left,) = exit_.left
    assert left.parked == (Parked(run_id=run_id, version=None, why=Why.DAMAGED),)
    assert left.wake_at is None
    assert 30 * MINUTE <= elapsed(shop) < 33 * MINUTE
    assert told(shop, RECORD_REASON) == [run_id]
    assert shop.heard.notices[-1].reason.startswith(
        "this run's saved state cannot be read, so relay"
    )
    assert parked_keys(channel, "unread") == [f"unread/{run_id}/unread"]
    assert not unparked_work(shop.backend, left.parked, left.cutover_at, shop.wall())


def test_a_restart_does_not_tell_the_owner_again(shop: Shop, exit_: Exit) -> None:
    run_id = shop.submit("one")
    record_file(shop, run_id).write_text("{")
    channel = RecordingChannel()
    assert exit_.loop(channel=channel) == IDLE
    before = elapsed(shop)
    assert exit_.loop(channel=channel) == IDLE
    assert len(exit_.left) == 2
    assert elapsed(shop) - before < 5 * MINUTE
    assert told(shop, RECORD_REASON) == [run_id]
    assert parked_keys(channel, "unread") == [f"unread/{run_id}/unread"]


def test_a_notice_the_notifier_refused_is_sent_again_and_then_once(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = shop.submit("one")
    record_file(shop, run_id).write_text("{")
    refused: list[str] = []
    real = shop.heard.notify

    def flaky(notice: Notice) -> None:
        if notice.reason == RECORD_REASON and not refused:
            refused.append(notice.run_id)
            raise OSError("the notice file is away")
        real(notice)

    monkeypatch.setattr(shop.heard, "notify", flaky)
    assert exit_.loop() == IDLE
    assert refused == [run_id]
    assert told(shop, RECORD_REASON) == [run_id]
    assert exit_.loop() == IDLE
    assert told(shop, RECORD_REASON) == [run_id]


def test_a_repaired_record_ends_the_park_and_the_run_is_worked(shop: Shop, exit_: Exit) -> None:
    run_id = shop.submit("one")
    path = record_file(shop, run_id)
    good = path.read_text()
    path.write_text("{")
    assert exit_.loop() == IDLE
    (left,) = exit_.left
    path.write_text(good)
    assert unparked_work(shop.backend, left.parked, left.cutover_at, shop.wall())
    shop.until(lambda: shop.state(run_id) is not RunState.QUEUED)


def test_a_request_that_cannot_be_read_parks_the_run_and_tells_the_owner(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    control_file(shop, run_id).write_text("{")
    version = shop.records.run(run_id).version
    channel = RecordingChannel()
    assert exit_.loop(stop=lambda: elapsed(shop) >= 29 * MINUTE, channel=channel) == 0
    assert exit_.left == []
    assert told(shop, CONTROL_REASON) == []
    assert exit_.loop(channel=channel) == IDLE
    (left,) = exit_.left
    assert left.parked == (Parked(run_id=run_id, version=version, why=Why.DAMAGED),)
    assert told(shop, CONTROL_REASON) == [run_id]
    assert parked_keys(channel, "control") == [f"control/{run_id}/{version}"]
    assert shop.state(run_id) is RunState.QUEUED
    assert not unparked_work(shop.backend, left.parked, left.cutover_at, shop.wall())


def test_a_repaired_request_ends_the_park_and_the_run_is_worked(shop: Shop, exit_: Exit) -> None:
    run_id = shop.submit("one")
    path = control_file(shop, run_id)
    path.write_text("{")
    assert exit_.loop() == IDLE
    assert shop.state(run_id) is RunState.QUEUED
    path.unlink()
    shop.until(lambda: shop.state(run_id) is not RunState.QUEUED)
    assert not (shop.root / DAMAGED).read_text().count(run_id)


def test_a_run_parked_for_its_request_stays_parked_when_the_loop_restarts_hours_later(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    control_file(shop, run_id).write_text("{")
    version = shop.records.run(run_id).version
    channel = RecordingChannel()
    assert exit_.loop(release="v1.0.0", channel=channel) == IDLE
    parked_at = Damage.open(shop.root, print, "v1.0.0").parked(run_id, version)
    assert parked_at is not None
    shop.wall.now = shop.wall.now + timedelta(hours=3)
    again = elapsed(shop)
    assert exit_.loop(release="v1.0.0", channel=channel) == IDLE
    assert elapsed(shop) - again < 5 * MINUTE
    kept = Damage.open(shop.root, print, "v1.0.0").parked(run_id, version)
    assert kept is not None
    assert (kept.since, kept.told) == (parked_at.since, True)
    assert exit_.left[1].parked == exit_.left[0].parked
    assert told(shop, CONTROL_REASON) == [run_id]
    assert parked_keys(channel, "control") == [f"control/{run_id}/{version}"]


def test_a_manifest_with_a_field_this_release_lacks_takes_the_same_path(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    newer(shop, run_id)
    version = shop.records.run(run_id).version
    channel = RecordingChannel()
    assert exit_.loop(stop=lambda: elapsed(shop) >= 29 * MINUTE, channel=channel) == 0
    assert exit_.left == []
    assert exit_.loop(channel=channel) == IDLE
    (left,) = exit_.left
    assert left.parked == (Parked(run_id=run_id, version=version, why=Why.DAMAGED),)
    assert 30 * MINUTE <= elapsed(shop) < 36 * MINUTE
    assert told(shop, NEWER_REASON) == [run_id]
    (message,) = [each for each in channel.sent if each.key.startswith("newer/")]
    assert message.title == f"Relay is too old for a run in {shop.records.run(run_id).project_id}"
    assert message.body == (
        f"Run {run_id[:8]} may need a newer relay than this machine has. "
        "Update relay, or cancel the run."
    )
    assert not unparked_work(shop.backend, left.parked, left.cutover_at, shop.wall())


def test_a_manifest_that_does_not_parse_is_unreadable_and_not_newer(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    manifest_file(shop, run_id).write_text("{")
    assert exit_.loop() == IDLE
    assert told(shop, UNREADABLE_REASON) == [run_id]


def test_the_park_holds_on_the_same_release_and_ends_with_a_newer_one(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    good = newer(shop, run_id)
    assert exit_.loop(release="v1.0.0") == IDLE
    manifest_file(shop, run_id).write_text(good)
    assert exit_.loop(release="v1.0.0") == IDLE
    assert shop.state(run_id) is RunState.QUEUED
    assert json.loads((shop.root / DAMAGED).read_text())["runs"][run_id]["release"] == "v1.0.0"
    shop.until(lambda: shop.state(run_id) is not RunState.QUEUED, release="v1.1.0")


def test_an_owners_cancel_is_applied_to_a_parked_damaged_run(shop: Shop, exit_: Exit) -> None:
    run_id = shop.submit("one")
    newer(shop, run_id)
    assert exit_.loop(release="v1.0.0") == IDLE
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    assert exit_.loop(release="v1.0.0") == IDLE
    assert shop.state(run_id) is RunState.CANCELLED


def test_a_failure_that_is_not_about_reading_the_run_is_never_parked_as_damaged(
    shop: Shop, exit_: Exit
) -> None:
    shop.submit("one")

    def broken(workspace: Workspace) -> object:
        raise RuntimeError("the disk is full")

    assert exit_.loop(make_worker=broken) == IDLE
    (left,) = exit_.left
    assert [each.why for each in left.parked] == [Why.BACKOFF]
    assert not (shop.root / "loop" / "damaged.json").exists()


def test_a_validation_error_from_the_controllers_own_code_is_not_damage(
    shop: Shop, exit_: Exit
) -> None:
    shop.submit("one")

    def broken(workspace: Workspace) -> object:
        return RunManifest.model_validate({"from_the_controller": 1})

    assert exit_.loop(make_worker=broken) == IDLE
    (left,) = exit_.left
    assert [each.why for each in left.parked] == [Why.BACKOFF]
    assert not (shop.root / "loop" / "damaged.json").exists()


@pytest.mark.parametrize("record", [False, True], ids=["manifest", "record"])
def test_a_park_is_judged_again_a_day_after_it_was_last_judged(
    shop: Shop, exit_: Exit, record: bool
) -> None:
    run_id = shop.submit("one")
    if record:
        record_file(shop, run_id).write_text("{")
    else:
        newer(shop, run_id)
    assert exit_.loop(release="v1.0.0") == IDLE
    (first,) = exit_.left
    shop.wall.now = shop.wall.now + timedelta(days=1)
    again = elapsed(shop)
    assert exit_.loop(release="v1.0.0") == IDLE
    assert len(exit_.left) == 2
    assert 30 * MINUTE <= elapsed(shop) - again < 40 * MINUTE
    assert exit_.left[1].parked == first.parked


def test_a_pause_waits_while_the_run_is_parked_and_a_cancel_that_fails_does_not_unpark_it(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = shop.submit("one")
    newer(shop, run_id)
    assert exit_.loop(release="v1.0.0") == IDLE
    version = shop.records.run(run_id).version
    shop.backend.control.request(run_id, Wanted.PAUSED, OWNER, shop.wall())
    assert exit_.loop(release="v1.0.0") == IDLE
    assert shop.state(run_id) is RunState.QUEUED
    assert shop.records.run(run_id).version == version

    def broken(self: object, run: object) -> bool:
        raise RuntimeError("the lock is away")

    monkeypatch.setattr(Owner, "settle", broken)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    assert exit_.loop(release="v1.0.0") == IDLE
    held = Damage.open(shop.root, print, "v1.0.0").parked(run_id, version)
    assert held is not None
    assert shop.state(run_id) is RunState.QUEUED


def test_damage_in_the_runs_own_records_does_not_promise_that_a_cancel_brings_it_back(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    task = make_task(shop.records, run_id)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    (shop.records._run_directory(run_id) / "tasks" / task.task_id / "task.json").write_text("{")
    channel = RecordingChannel()
    assert exit_.loop(release="v1.0.0", channel=channel) == IDLE
    assert told(shop, KEPT_REASON) == [run_id]
    (message,) = [each for each in channel.sent if each.key.startswith("kept/")]
    assert "cancel" not in message.body
    assert exit_.loop(release="v1.0.0") == IDLE
    assert shop.state(run_id) is RunState.QUEUED


@pytest.mark.parametrize(
    ("break_run", "prefix", "stem"),
    [
        (lambda shop, run_id: record_file(shop, run_id).write_text("{"), "unread", "can't read a"),
        (newer, "newer", "is too old for a"),
    ],
    ids=["record", "manifest"],
)
def test_a_parked_notice_names_the_project_the_store_still_holds(
    shop: Shop, exit_: Exit, break_run: Callable[[Shop, str], object], prefix: str, stem: str
) -> None:
    run_id = shop.submit("one")
    project = shop.records.run(run_id).project_id
    break_run(shop, run_id)
    channel = RecordingChannel()
    assert exit_.loop(channel=channel) == IDLE
    (message,) = [sent for sent in channel.sent if sent.key.startswith(f"{prefix}/")]
    assert message.title == f"Relay {stem} run in {project}"


def test_a_parked_notice_goes_without_a_project_when_none_can_be_read(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    manifest_file(shop, run_id).write_text("{")
    record_file(shop, run_id).write_text("{")
    channel = RecordingChannel()
    assert exit_.loop(channel=channel) == IDLE
    (message,) = [sent for sent in channel.sent if sent.key.startswith("unread/")]
    assert message.title == "Relay can't read a run"

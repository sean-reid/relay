"""A run cancelled while its pull request is open, whether or not a publish ever returns to it."""

import subprocess
import threading
import time
from datetime import timedelta
from typing import Any

import pytest
from fake_github import Reply
from loop_support import Shop
from recording_channel import RecordingChannel
from slice_support import OWNER, scripted
from telling_support import kinds, start

from relay_controller import autopublish
from relay_controller.channels import ChannelError
from relay_controller.local import carry
from relay_controller.loop_control import Owner
from relay_controller.messages import Kind
from relay_domain.control import Wanted
from relay_domain.publishing import MERGED_LATE, OPENED_LATE, unchecked_problem
from relay_domain.states import RunState
from relay_publish.github_app import AppSession
from relay_publish.publish import branch_name
from relay_store.local import LocalStore


def opened_and_forgotten(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, channel: Any, killed: bool = False
) -> str:
    """A run whose pull request is open on GitHub while its record still says publishing."""
    start(shop, channel)
    run_id = shop.submit("open then cancelled", at=shop.wall())
    carry(shop.records, shop.records, shop.backend.scratch, run_id, scripted(), shop.wall)
    shop.records.request_publish(shop.records.run(run_id), OWNER, shop.wall())
    real = LocalStore.advance

    def dies(self: LocalStore, record: Any, target: Any, **kwargs: Any) -> Any:
        if target is RunState.COMPLETED_WITH_PR:
            raise OSError("the machine went down")
        return real(self, record, target, **kwargs)

    monkeypatch.setattr(LocalStore, "advance", dies)
    recorded = LocalStore.fail_publish
    if killed:
        monkeypatch.setattr(LocalStore, "fail_publish", lambda self, request, *args: request)
    shop.loop(channel=channel)
    monkeypatch.setattr(LocalStore, "advance", real)
    if killed:
        monkeypatch.setattr(LocalStore, "fail_publish", recorded)
        assert shop.records.publish_request(run_id) is not None
        assert shop.records.publish_request(run_id).problem is None  # type: ignore[union-attr]
    assert shop.state(run_id) is RunState.PUBLISHING
    [pull] = shop.pulls(run_id)
    pushed = subprocess.run(
        ["git", "-C", str(shop.remote), "rev-parse", branch_name(run_id)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    pull["head"]["sha"] = pushed
    return run_id


def test_a_cancel_applied_before_any_retry_finds_the_pull_request_and_tells_the_owner(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel([ChannelError("down")])
    run_id = opened_and_forgotten(shop, monkeypatch, channel)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(6, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED
    request = shop.records.publish_request(run_id)
    assert request is not None
    url = shop.pulls(run_id)[0]["html_url"]
    assert request.problem == (
        f"{OPENED_LATE}{url}, but the owner asked to cancel the run before that was recorded; "
        "close it"
    )
    assert kinds(channel) == [Kind.PUBLISH_LATE]
    shop.cycles(6, channel=channel)
    assert kinds(channel) == [Kind.PUBLISH_LATE]
    assert len(shop.pulls(run_id)) == 1


def fails(self: Any, run: Any) -> str:
    raise OSError("no route to GitHub")


def test_a_cancel_goes_through_and_says_it_could_not_check_when_the_look_fails(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    run_id = opened_and_forgotten(shop, monkeypatch, channel)
    monkeypatch.setattr(type(shop.publisher), "open_pull", fails)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED
    request = shop.records.publish_request(run_id)
    assert request is not None
    assert request.problem == unchecked_problem(branch_name(run_id))
    assert kinds(channel) == [Kind.PUBLISH_LATE]


def test_a_merged_pull_request_is_recorded_as_merged_without_asking_to_close_it(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    run_id = opened_and_forgotten(shop, monkeypatch, channel)
    [pull] = shop.pulls(run_id)
    pull["state"] = "closed"
    pull["merged_at"] = "2026-11-25T14:00:00Z"
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    request = shop.records.publish_request(run_id)
    assert request is not None
    assert request.problem == (
        f"{MERGED_LATE}{pull['html_url']}, but the owner asked to cancel the run "
        "before that was recorded"
    )
    assert "close it" not in (request.problem or "")


def test_a_run_that_never_began_publishing_gets_nothing_recorded(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    run_id = shop.submit("never asked", at=shop.wall())
    carry(shop.records, shop.records, shop.backend.scratch, run_id, scripted(), shop.wall)
    monkeypatch.setattr(type(shop.publisher), "open_pull", fails)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED
    assert shop.records.publish_request(run_id) is None
    assert kinds(channel) == []


def test_a_request_pending_with_the_pull_request_open_is_called_unchecked_when_the_look_fails(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    run_id = opened_and_forgotten(shop, monkeypatch, channel, killed=True)
    monkeypatch.setattr(type(shop.publisher), "open_pull", fails)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED
    request = shop.records.publish_request(run_id)
    assert request is not None
    assert request.problem == unchecked_problem(branch_name(run_id))
    assert kinds(channel) == [Kind.PUBLISH_LATE]


def test_a_request_pending_with_the_pull_request_open_gives_its_address_when_the_look_works(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    run_id = opened_and_forgotten(shop, monkeypatch, channel, killed=True)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    request = shop.records.publish_request(run_id)
    assert request is not None
    url = shop.pulls(run_id)[0]["html_url"]
    assert (request.problem or "").startswith(f"{OPENED_LATE}{url}")
    assert kinds(channel) == [Kind.PUBLISH_LATE]


def test_a_run_with_a_request_and_no_candidate_gets_nothing_recorded(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    run_id = shop.submit("asked nothing to publish", at=shop.wall())
    carry(shop.records, shop.records, shop.backend.scratch, run_id, scripted(), shop.wall)
    shop.records.request_publish(shop.records.run(run_id), OWNER, shop.wall())
    monkeypatch.setattr(LocalStore, "candidate", lambda self, run_id: None)
    monkeypatch.setattr(type(shop.publisher), "open_pull", fails)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED
    request = shop.records.publish_request(run_id)
    assert request is not None
    assert request.problem is None
    assert kinds(channel) == []


def test_a_record_that_cannot_be_written_does_not_hold_the_cancel(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    run_id = opened_and_forgotten(shop, monkeypatch, channel)

    def refuses(self: LocalStore, *args: Any) -> Any:
        raise OSError("the disk went away")

    monkeypatch.setattr(LocalStore, "fail_publish", refuses)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED


def test_the_look_is_made_once_however_often_the_cancel_is_tried(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    run_id = opened_and_forgotten(shop, monkeypatch, channel)
    looks: list[str] = []

    def counted(self: Any, run: Any) -> None:
        looks.append(run.run_id)
        raise OSError("no route to GitHub")

    real = Owner.settle
    failures: list[int] = []

    def settles_late(self: Owner, run: Any) -> bool:
        if len(failures) < 2:
            failures.append(1)
            raise OSError("the store hiccuped")
        return real(self, run)

    monkeypatch.setattr(type(shop.publisher), "open_pull", counted)
    monkeypatch.setattr(Owner, "settle", settles_late)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    for _ in range(3):
        shop.wall.jump(timedelta(minutes=10))
        shop.cycles(2, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED
    assert len(failures) == 2
    assert looks == [run_id]


def test_the_look_does_not_wait_out_a_rate_limit(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = opened_and_forgotten(shop, monkeypatch, RecordingChannel())
    run = shop.records.run(run_id)
    shop.github.script(Reply(429, "slow down", {"Retry-After": "2"}))
    slept = len(shop.wall.slept)
    asked: list[float] = []
    refuse = autopublish._refuse_to_wait

    def noted(seconds: float) -> None:
        asked.append(seconds)
        refuse(seconds)

    monkeypatch.setattr(autopublish, "_refuse_to_wait", noted)
    with pytest.raises(TimeoutError, match="GitHub asked to wait"):
        shop.publisher.open_pull(run)
    assert asked == [2.0]
    assert len(shop.wall.slept) == slept


def test_the_look_ends_when_github_does_not_answer(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = opened_and_forgotten(shop, monkeypatch, RecordingChannel())
    run = shop.records.run(run_id)
    release = threading.Event()
    monkeypatch.setattr(AppSession, "find", lambda self, *args: release.wait(5) and ())
    monkeypatch.setattr(autopublish, "LOOKUP_SECONDS", 0.2)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        shop.publisher.open_pull(run)
    assert time.monotonic() - started < 2
    release.set()

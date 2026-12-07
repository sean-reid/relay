"""A run cancelled while its pull request is open, whether or not a publish ever returns to it."""

import subprocess
from typing import Any

import pytest
from loop_support import Shop
from recording_channel import RecordingChannel
from slice_support import OWNER, scripted
from telling_support import kinds, start

from relay_controller.channels import ChannelError
from relay_controller.local import carry
from relay_controller.messages import Kind
from relay_domain.control import Wanted
from relay_domain.publishing import OPENED_LATE
from relay_domain.states import RunState
from relay_publish.publish import branch_name
from relay_store.local import LocalStore


def opened_and_forgotten(shop: Shop, monkeypatch: pytest.MonkeyPatch, channel: Any) -> str:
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
    shop.loop(channel=channel)
    monkeypatch.setattr(LocalStore, "advance", real)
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


def test_a_cancel_goes_through_when_the_look_for_a_pull_request_fails(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = RecordingChannel()
    run_id = opened_and_forgotten(shop, monkeypatch, channel)

    def fails(self: Any, run: Any) -> str:
        raise OSError("no route to GitHub")

    monkeypatch.setattr(type(shop.publisher), "open_pull", fails)
    shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
    shop.cycles(4, channel=channel)
    assert shop.state(run_id) is RunState.CANCELLED
    assert kinds(channel) == []

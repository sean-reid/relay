"""A publish the token function refuses for a reason only the owner can change: tried once, told
once, and tried again only when the owner asks."""

import io
import json
from datetime import timedelta
from typing import Any

import pytest
from fake_github import TOKEN
from idle_support import Exit
from loop_support import Shop
from recording_channel import RecordingChannel
from slice_support import OWNER
from telling_support import on_request, start, state_file

import relay_publish.brokered as brokered
from relay_controller.idling import IDLE
from relay_controller.messages import Kind
from relay_domain.publishing import WAITS_FOR_OWNER, awaits_owner
from relay_domain.states import RunState
from relay_domain.work import next_work
from relay_store.work_view import store_views

# The sentence a relay that retried this refusal left on a request.
EARLIER = (
    "Publishing to OWNER/REPO is not allowed yet. Install the App, run `relay cloud up "
    "--github-allow NAME`, or add it to /relay/config/broker_repositories. In clones, uv run."
)


class TokenFunction:
    """The Lambda service: every invoke is counted and answers with `reply`."""

    def __init__(self) -> None:
        self.reply: dict[str, str] = {"refused": "repository_not_listed"}
        self.calls = 0

    def invoke(self, **call: Any) -> dict[str, Any]:
        self.calls += 1
        return {"Payload": io.BytesIO(json.dumps(self.reply).encode())}

    def allow(self) -> None:
        self.reply = {
            "token": TOKEN,
            "expires_at": "2099-01-01T00:00:00Z",
            "repository": "OWNER/REPO",
        }


@pytest.fixture
def function(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> TokenFunction:
    made = TokenFunction()
    monkeypatch.setenv("RELAY_GITHUB_TOKEN_FUNCTION", "relay-github-token")
    monkeypatch.setattr(brokered, "_client", lambda: made)
    return made


def asked(shop: Shop, channel: RecordingChannel) -> str:
    """A run in publishing whose owner asked for its pull request."""
    start(shop, channel)
    run = shop.submit("unlisted", on_request, at=shop.wall())
    shop.until(lambda: shop.state(run) is RunState.PUBLISHING, channel=channel)
    shop.records.request_publish(shop.records.run(run), OWNER, shop.wall())
    return run


def hours_pass(shop: Shop, channel: RecordingChannel) -> None:
    """Three hours and more, in one loop process and across restarts of it."""
    for _ in range(3):
        shop.wall.jump(timedelta(hours=1, minutes=1))
        shop.cycles(3, channel=channel)
        shop.loop(channel=channel)


def stuck(channel: RecordingChannel) -> list[str]:
    return [message.key for message in channel.sent if message.kind is Kind.PUBLISH_STUCK]


def problem(shop: Shop, run: str) -> str:
    request = shop.records.publish_request(run)
    assert request is not None
    assert request.problem is not None
    return request.problem


@pytest.mark.parametrize("reason", ["repository_not_listed", "no_app", "manifest_repository"])
def test_the_refusal_is_asked_for_once_and_told_once(
    shop: Shop, function: TokenFunction, reason: str
) -> None:
    function.reply = {"refused": reason}
    channel = RecordingChannel()
    run = asked(shop, channel)
    shop.loop(channel=channel)
    hours_pass(shop, channel)
    assert function.calls == 1
    assert len(stuck(channel)) == 1
    assert awaits_owner(problem(shop, run))


def test_a_loop_that_stopped_before_marking_the_run_stuck_still_tells_once(
    shop: Shop, function: TokenFunction
) -> None:
    channel = RecordingChannel()
    run = asked(shop, channel)
    request = shop.records.publish_request(run)
    assert request is not None
    held = f"Publishing is not allowed. {WAITS_FOR_OWNER}"
    shop.records.fail_publish(request, held, shop.wall())
    assert run not in state_file(shop)["runs"]
    shop.loop(channel=channel)
    hours_pass(shop, channel)
    assert len(stuck(channel)) == 1
    assert function.calls == 0


def test_try_again_asks_at_once_and_publishes_once_allowed(
    shop: Shop, function: TokenFunction
) -> None:
    channel = RecordingChannel()
    run = asked(shop, channel)
    shop.loop(channel=channel)
    function.allow()
    shop.wall.jump(timedelta(seconds=1))
    shop.records.request_publish(shop.records.run(run), OWNER, shop.wall())
    shop.loop(channel=channel)
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert function.calls == 2


def test_a_loop_with_only_such_a_run_sleeps_with_no_time_to_wake(
    shop: Shop, function: TokenFunction
) -> None:
    run = asked(shop, RecordingChannel())
    shop.loop()
    exit_ = Exit(shop)
    assert exit_.loop() == IDLE
    (left,) = exit_.left
    assert (left.wake_at, left.parked) == (None, ())
    later = shop.wall() + timedelta(days=2)
    backend = shop.backend
    found = store_views(backend.records, backend.inputs, backend.control, later, backend.scratch)
    cutover = state_file(shop)["cutover_at"]
    assert not next_work([each.view for each in found.views], cutover, later, found.month).now
    assert shop.state(run) is RunState.PUBLISHING
    assert function.calls == 1


@pytest.mark.parametrize("first", ["hourly_limit", "earlier sentence"])
def test_a_run_retrying_across_the_upgrade_is_tried_once_more_and_then_waits(
    shop: Shop, function: TokenFunction, first: str
) -> None:
    channel = RecordingChannel()
    function.reply = {"refused": "hourly_limit"}
    run = asked(shop, channel)
    if first == "earlier sentence":
        request = shop.records.publish_request(run)
        assert request is not None
        shop.records.fail_publish(request, EARLIER, shop.wall())
    else:
        shop.loop(channel=channel)
        assert not awaits_owner(problem(shop, run))
    before = function.calls
    function.reply = {"refused": "repository_not_listed"}
    hours_pass(shop, channel)
    assert function.calls == before + 1
    assert awaits_owner(problem(shop, run))
    assert len(stuck(channel)) == 1
    assert shop.state(run) is RunState.PUBLISHING


def test_a_refusal_that_could_not_be_recorded_still_has_a_time_to_wake(
    shop: Shop, function: TokenFunction, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = asked(shop, RecordingChannel())

    def down(*_: object) -> None:
        raise OSError("the store is down")

    monkeypatch.setattr(shop.records, "fail_publish", down)
    shop.loop()
    exit_ = Exit(shop)
    assert exit_.loop() == IDLE
    (left,) = exit_.left
    assert left.wake_at is not None
    assert [each.run_id for each in left.parked] == [run]

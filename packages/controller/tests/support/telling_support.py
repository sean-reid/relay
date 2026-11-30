"""Helpers for the tests of what the loop tells the owner's phone."""

import json
from datetime import timedelta
from typing import Any

from loop_support import Shop
from question_support import ASK
from recording_channel import RecordingChannel
from slice_support import GOOD, altered

from relay_controller.channels import Channel
from relay_controller.messages import Kind, Message
from relay_controller.scripted import Step
from relay_domain.states import RunState

CRASH = Step(crash=True)
DEADLINE_HOURS = 2


def on_request(run: dict[str, Any]) -> None:
    run["policy"]["publication"] = "on_request"


def fast_deadline(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=DEADLINE_HOURS, max_infrastructure_retries=2)


def patient(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=720, max_infrastructure_retries=2)


def asking(shop: Shop) -> None:
    shop.script = altered(api=(ASK, *GOOD.tasks["api"]))


def kinds(channel: RecordingChannel) -> list[Kind]:
    return [message.kind for message in channel.sent]


def keys(channel: RecordingChannel) -> list[str]:
    return [message.key for message in channel.sent]


def about(channel: RecordingChannel, kind: Kind) -> list[Message]:
    return [message for message in channel.sent if message.kind is kind]


def start(shop: Shop, channel: Channel) -> None:
    """The loop's first start with a channel, on a store with nothing in it yet."""
    shop.loop(channel=channel)


def waiting(shop: Shop, run_id: str) -> bool:
    return shop.state(run_id) is RunState.NEEDS_INPUT


def finish_without_telling(shop: Shop, *run_ids: str) -> None:
    """Carry the runs to completion with no channel, as a loop run before notifications existed."""
    shop.until(lambda: all(shop.state(r) is RunState.COMPLETED_WITH_PR for r in run_ids))


def end_by_deadline(shop: Shop, run_id: str) -> None:
    shop.loop()
    assert shop.state(run_id) is RunState.RUNNING
    shop.wall.jump(timedelta(hours=DEADLINE_HOURS + 12))
    shop.loop()
    assert shop.state(run_id) is RunState.INCOMPLETE


def state_file(shop: Shop) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((shop.root / "loop" / "state.json").read_text())
    return loaded


def notices_text(shop: Shop) -> str:
    path = shop.root / "loop" / "notices.jsonl"
    return path.read_text() if path.exists() else ""

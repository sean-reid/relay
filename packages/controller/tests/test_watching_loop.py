"""A real loop and a real watcher over one store."""

import json
import socket
from datetime import datetime, timedelta

import pytest
from loop_support import START, Shop
from recording_channel import RecordingChannel

from relay_controller.messages import loop_key
from relay_controller.watching import Verdict, Watcher


def cycle_of(shop: Shop) -> int:
    path = shop.root / "loop" / "heartbeat.json"
    return int(json.loads(path.read_text())["cycle"]) if path.exists() else 0


def crash_after(shop: Shop, cycles: int) -> None:
    """Run the loop until its third cycle, then let it die by an exception, as a crash does."""

    def stop() -> bool:
        if cycle_of(shop) >= cycles:
            raise RuntimeError("the loop died")
        return False

    (shop.root / "loop" / "heartbeat.json").unlink(missing_ok=True)
    with pytest.raises(RuntimeError):
        shop.loop(stop=stop, once=False)


def test_the_watcher_announces_a_loop_that_died_and_not_one_the_owner_stopped(shop: Shop) -> None:
    channel = RecordingChannel()
    process_is_up = [True]
    watcher = Watcher(
        shop.root,
        shop.backend.outbox,
        channel,
        clock=shop.wall,
        monotonic=lambda: (shop.wall.now - START).total_seconds(),
        interval=60.0,
        say=lambda line: None,
        host=socket.gethostname(),
        is_alive=lambda pid: process_is_up[0],
        settle=False,
    )
    shop.submit("one")
    assert watcher.check().verdict is Verdict.NEVER_STARTED

    crash_after(shop, 3)
    assert watcher.check().verdict is Verdict.RUNNING

    process_is_up[0] = False
    for _ in range(4):
        shop.wall.jump(timedelta(seconds=60))
        assert watcher.check().verdict is Verdict.STOPPED
    (first,) = channel.sent

    process_is_up[0] = True
    shop.cycles(2)
    assert watcher.check().verdict is Verdict.STOPPED_ON_REQUEST
    process_is_up[0] = False
    shop.wall.jump(timedelta(hours=3))
    assert watcher.check().verdict is Verdict.STOPPED_ON_REQUEST
    assert len(channel.sent) == 1

    process_is_up[0] = True
    crash_after(shop, 2)
    assert watcher.check().verdict is Verdict.RUNNING
    shop.wall.jump(timedelta(hours=3))
    assert watcher.check().verdict is Verdict.STOPPED
    assert len(channel.sent) == 2
    assert channel.sent[0] is first
    written = json.loads((shop.root / "loop" / "heartbeat.json").read_text())["at"]
    assert channel.sent[1].key == loop_key(datetime.fromisoformat(written))
    assert channel.sent[1].key != first.key

"""A real loop and a real watcher over one store."""

import socket
from datetime import timedelta

from loop_support import START, Shop
from recording_channel import RecordingChannel

from relay_controller.messages import loop_key
from relay_controller.watching import Verdict, Watcher


def test_the_watcher_announces_a_loop_that_stopped_and_not_one_that_started_again(
    shop: Shop,
) -> None:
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
    )
    shop.submit("one")
    assert watcher.check().verdict is Verdict.NEVER_STARTED

    shop.cycles(3)
    assert watcher.check().verdict is Verdict.RUNNING

    process_is_up[0] = False
    for _ in range(4):
        shop.wall.jump(timedelta(seconds=60))
        assert watcher.check().verdict is Verdict.STOPPED
    (first,) = channel.sent

    process_is_up[0] = True
    shop.cycles(2)
    assert watcher.check().verdict is Verdict.RUNNING
    assert len(channel.sent) == 1

    shop.wall.jump(timedelta(minutes=11))
    assert watcher.check().verdict is Verdict.STOPPED
    assert len(channel.sent) == 2
    assert channel.sent[0] is first
    assert channel.sent[1].key == loop_key(shop.wall.now - timedelta(minutes=11))
    assert channel.sent[1].key != first.key

"""The idle exit's two hooks for loop tests, recording the order they were called in."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from loop_support import START, Shop

from relay_controller.heartbeat import Heartbeat
from relay_controller.idling import IdleExit, Sleeping
from relay_store.errors import StoreUnavailableError

IDLE_AFTER = 600.0


def elapsed(shop: Shop) -> float:
    return (shop.wall.now - START).total_seconds()


@dataclass
class Exit:
    """The idle exit's two hooks, recording the order they were called in."""

    shop: Shop
    after: float = IDLE_AFTER
    min_uptime: float = 0.0
    fail: bool = False
    order: list[str] = field(default_factory=list)
    left: list[Sleeping] = field(default_factory=list)
    beats: list[Heartbeat] = field(default_factory=list)
    said: list[str] = field(default_factory=list)

    def config(self) -> IdleExit:
        return IdleExit(self.after, self.min_uptime, 0.0, self._flush, self._record)

    def _flush(self) -> None:
        self.order.append("flush")

    def _record(self, sleeping: Sleeping, now: datetime) -> None:
        self.order.append("record")
        if self.fail:
            raise StoreUnavailableError("the table is away")
        self.left.append(sleeping)

    def loop(self, stop: Callable[[], bool] = lambda: False, **options: Any) -> int:
        return self.shop.loop(
            stop=stop,
            once=False,
            idle=self.config(),
            monotonic=lambda: elapsed(self.shop),
            say=self.said.append,
            on_beat=self.beats.append,
            **options,
        )

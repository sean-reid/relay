"""Whether the worker may start another run's step now: what the machine has, what the running
steps weigh, and the order the waiting ones get in.

A step weighs what its environments say: memory (the container's limit, the gateway holder, the
container's shim, and the export of its tree on the host), CPUs, and disk. The machine offers its
memory less a reserve that grows with each slot, its CPUs times an overcommit factor, its free
disk less a floor, and `max_concurrent` steps. A step is admitted when all four fit. A step
heavier than the whole machine is admitted when nothing else runs, with the lowered memory limit
it gets today. A step that has waited `PATIENCE` holds back every step that began waiting after
it, so a big step cannot be starved by a stream of small ones.
"""

import math
import shutil
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from relay_controller.environments import ENVIRONMENTS, Environment
from relay_controller.sandbox_cpu import machine_cpus
from relay_controller.sandbox_memory import (
    GIB,
    HOLDER_MIB,
    MIB,
    loop_shares_memory,
    machine_memory,
    reserve_for,
    size_of,
)
from relay_controller.sentences import CPUS_IN_USE, DISK_SPOKEN_FOR, MEMORY_IN_USE

__all__ = [
    "UNKNOWN",
    "Admission",
    "Capacity",
    "Cost",
    "capacity_of_machine",
    "cost_of",
    "cost_of_environments",
    "shortfall",
]

PATIENCE = timedelta(minutes=15)
OVERCOMMIT = 1.5
SHIM_BYTES = 28 * MIB
DISK_FLOOR = 10 * GIB
DISK_BASE = GIB


@dataclass(frozen=True)
class Cost:
    """What one step holds while it runs: bytes of memory, CPUs, and bytes of disk. A step that
    is `alone` is not known well enough to weigh and starts only when nothing runs, and nothing
    starts beside it."""

    memory: int
    cpus: float
    disk: int
    alone: bool = False

    def widest(self, other: "Cost") -> "Cost":
        return Cost(
            max(self.memory, other.memory),
            max(self.cpus, other.cpus),
            max(self.disk, other.disk),
            self.alone or other.alone,
        )

    def __add__(self, other: "Cost") -> "Cost":
        return Cost(self.memory + other.memory, self.cpus + other.cpus, self.disk + other.disk)


NOTHING = Cost(0, 0.0, 0)
UNKNOWN = Cost(0, 0.0, 0, alone=True)


@dataclass(frozen=True)
class Capacity:
    """What the machine offers: the same three figures as a `Cost`, and how many steps at most."""

    memory: float
    cpus: float
    disk: float
    count: int


def cost_of(environment: Environment) -> Cost:
    """The weight of a step in `environment`, from the environment table."""
    export = environment.max_output_bytes
    memory = size_of(environment.memory) + HOLDER_MIB * MIB + SHIM_BYTES + export
    return Cost(memory, float(environment.cpus), max(DISK_BASE, 2 * export))


def cost_of_environments(names: Iterable[str]) -> Cost:
    """The widest weight among the environments `names`; one the table does not know makes the
    step run alone."""
    result = NOTHING
    for name in names:
        known = ENVIRONMENTS.get(name)
        result = result.widest(cost_of(known) if known is not None else UNKNOWN)
    return result


def shortfall(capacity: Capacity, running: Collection[Cost], step: Cost) -> str | None:
    """What stops `step` from starting beside `running`, or None when it may start.

    Nothing stops a step that starts alone, however heavy it is.
    """
    if not running:
        return None
    if step.alone or any(cost.alone for cost in running):
        return "a step that is not known well enough to weigh runs alone"
    if len(running) >= capacity.count:
        return f"all {capacity.count} slots are busy"
    held = NOTHING
    for cost in running:
        held += cost
    if held.memory + step.memory > capacity.memory:
        return MEMORY_IN_USE
    if held.cpus + step.cpus > capacity.cpus:
        return CPUS_IN_USE
    if held.disk + step.disk > capacity.disk:
        return DISK_SPOKEN_FOR
    return None


class Admission:
    """Decides, run by run and oldest run first, which steps start.

    `capacity` and `ceiling`, a count of slots that may be lower than the capacity's, are read at
    each decision. A step refused is waiting from the first refusal; one
    that has waited `patience` makes every step that began waiting after it wait too, until it
    starts, whatever would fit beside what runs.
    """

    def __init__(
        self,
        capacity: Callable[[], Capacity],
        patience: timedelta = PATIENCE,
        ceiling: Callable[[], int] | None = None,
    ) -> None:
        self._capacity = capacity
        self._ceiling = ceiling
        self._patience = patience
        self._waiting: dict[str, datetime] = {}
        self._decided: set[str] = set()

    def begin(self) -> None:
        """A cycle over every live run starts."""
        self._decided = set()

    def end(self) -> None:
        """That cycle ended: a step it did not ask about, because its run was paused, held,
        backed off or finished, is no longer waiting, so it holds nothing back."""
        self._waiting = {key: since for key, since in self._waiting.items() if key in self._decided}

    def restore(self, starts: Mapping[str, datetime]) -> None:
        """Take `starts` as the waits already under way; the first cycle drops any whose run
        is not asked about."""
        self._waiting = dict(starts)

    def waiting(self) -> Mapping[str, datetime]:
        return dict(self._waiting)

    def decide(
        self, key: str, cost: Cost, running: Mapping[str, Cost], now: datetime
    ) -> str | None:
        """None when the step `key` weighing `cost` may start beside `running`, else why not."""
        self._decided.add(key)
        capacity = self._capacity()
        if self._ceiling is not None:
            capacity = replace(capacity, count=min(capacity.count, self._ceiling()))
        reason = shortfall(capacity, running.values(), cost)
        if reason is None:
            ahead = self._starving(key, now)
            if ahead is not None:
                reason = f"it waits behind a step that has waited {self._patience}"
        if reason is None:
            self._waiting.pop(key, None)
            return None
        self._waiting.setdefault(key, now)
        return reason

    def _starving(self, key: str, now: datetime) -> str | None:
        mine = (self._waiting.get(key, now), key)
        for other, since in sorted(self._waiting.items(), key=lambda item: (item[1], item[0])):
            if other != key and (since, other) < mine and now - since >= self._patience:
                return other
        return None


def capacity_of_machine(
    max_concurrent: int,
    root: Path,
    memory: Callable[[], int | None] = machine_memory,
    cpus: Callable[[], int | None] = machine_cpus,
    free_disk: Callable[[Path], int] | None = None,
) -> Callable[[], Capacity]:
    """The capacity of this machine for up to `max_concurrent` steps; a figure the machine does
    not give is not a limit. Disk is the free space under `root` less `DISK_FLOOR`, read each time."""
    reserve = reserve_for(max_concurrent, loop_shares_memory())
    free = free_disk or (lambda path: shutil.disk_usage(path).free)

    def now() -> Capacity:
        total = memory()
        count = cpus()
        try:
            spare: float = max(free(root) - DISK_FLOOR, 0)
        except OSError:
            spare = math.inf
        return Capacity(
            math.inf if total is None else max(total - reserve, 0),
            math.inf if count is None else count * OVERCOMMIT,
            spare,
            max_concurrent,
        )

    return now

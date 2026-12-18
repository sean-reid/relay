"""How many CPUs a sandbox's container may use: what its environment weighs, or the machine's
count less one core for the loop and gateway when that is less, so a candidate that spins threads cannot starve the gateway and the
loop's lock renewal beside it. Containers join the cgroup parent the worker names, when it
names one, so the memory of all of them is bounded together."""

import os
from collections.abc import Callable

from relay_controller.dockerio import SandboxError

CGROUP_PARENT = "RELAY_SANDBOX_CGROUP_PARENT"

_machine: int | None = None


def forget() -> None:
    """Drop what was read of the machine, so the next limit reads it again."""
    global _machine
    _machine = None


def _read(ask: Callable[..., str] | None) -> int | None:
    count = getattr(os, "sched_getaffinity", None)
    if count is not None:
        return len(count(0)) or None
    if ask is None:
        return None
    try:
        return int(ask("info", "--format", "{{.NCPU}}", timeout=10).strip()) or None
    except (SandboxError, ValueError):
        return None


def machine_cpus(ask: Callable[..., str] | None = None) -> int | None:
    """The CPUs this machine has: the kernel's count on Linux, else what Docker's daemon says it
    has, which is the machine or its virtual machine. It is read once per process; None when
    neither says, and then it is read again next time."""
    global _machine
    if _machine is None:
        _machine = _read(ask)
    return _machine


def limit_cpus(weight: int, ask: Callable[..., str] | None = None) -> int | None:
    """The CPUs for a container whose environment weighs `weight`, never more than the machine
    has less one core kept for the loop and gateway (on a one-CPU machine, that one); None when
    the machine's count is unread, and then the container gets no limit."""
    machine = machine_cpus(ask)
    return None if machine is None else min(weight, max(1, machine - 1))


def cgroup_options() -> list[str]:
    """The option that puts a container under the cgroup parent the worker names, if it does."""
    parent = os.environ.get(CGROUP_PARENT, "").strip()
    return ["--cgroup-parent", parent] if parent else []

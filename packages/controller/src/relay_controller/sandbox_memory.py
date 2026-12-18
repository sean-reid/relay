"""How much memory a sandbox's container may have: what its environment asks for, or less when
the machine cannot give it.

A container can ask for more than the machine has, and a candidate that allocates until the
kernel's own out-of-memory killer acts takes the worker loop, the gateway and Docker with it
before the container's limit applies. So the limit is the machine's total memory less a reserve
for what runs beside the sandbox, when that is lower than the environment's own figure. The
containers get no swap (the limit and the swap limit are equal), so swap on the host does not
change this.

The reserve covers what runs at the same time as one sandbox container, in MiB:
  512  the operating system, an estimate for a small Linux server with no desktop;
  300  Docker's daemon and its container runtime, measured at about 270 with 14 more for each
       container's shim;
  600  the worker loop with its gateway, measured at a resident peak of 596 while a run's
       checks were in flight, so a measurement of the Python process on the machine this was
       written on, not of the Linux worker;
  128  the gateway's holder container, which Docker limits to exactly that.
Each running slot beyond the first adds SLOT_MIB for the loop's own growth, an estimate.
On Docker Desktop the daemon and the containers share a virtual machine and the loop runs
outside it, so on those platforms (macOS, Windows) the loop's 600 is left out.
"""

import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from relay_controller.dockerio import SandboxError

MIB = 1 << 20
GIB = 1 << 30
OS_MIB = 512
DOCKER_MIB = 300
LOOP_MIB = 600
HOLDER_MIB = 128
SLOT_MIB = 150
RESERVE = (OS_MIB + DOCKER_MIB + LOOP_MIB + HOLDER_MIB) * MIB
FLOOR = 512 * MIB
STEP = 128 * MIB
SIZE = re.compile(r"(\d+)([bkmg]?)", re.IGNORECASE)
UNITS = {"": 1, "b": 1, "k": 1 << 10, "m": MIB, "g": GIB}
MEMINFO = Path("/proc/meminfo")
MEMORY_KILLED = "killed by the memory limit"
PLATFORM = sys.platform
DESKTOP = ("darwin", "win32")


def size_of(text: str) -> int:
    """The bytes in a Docker size such as 512m or 10g."""
    found = SIZE.fullmatch(text.strip())
    if found is None:
        raise ValueError(f"{text!r} is not a memory size")
    return int(found.group(1)) * UNITS[found.group(2).lower()]


def shown(size: int) -> str:
    return f"{size / GIB:.1f} GB"


@dataclass(frozen=True)
class MemoryLimit:
    """The limit a container got: `wanted` is its environment's figure, `applied` what it was
    given, `machine` the machine's total memory."""

    wanted: int
    applied: int
    machine: int
    spelled: str = ""

    @property
    def lowered(self) -> bool:
        return self.applied < self.wanted

    @property
    def option(self) -> str:
        """The size to pass to docker: the environment's own text when its figure stands."""
        return str(self.applied) if self.lowered or not self.spelled else self.spelled

    def line(self) -> str:
        """Why the limit is what it is, for a limit that was lowered."""
        if self.applied == FLOOR:
            return (
                f"limit lowered from {shown(self.wanted)} to the least a container is given, "
                f"{shown(self.applied)}, because the machine has {shown(self.machine)}, which "
                "is no more than what runs beside a container needs"
            )
        return (
            f"limit lowered from {shown(self.wanted)} to {shown(self.applied)} because the "
            f"machine has {shown(self.machine)}"
        )

    def killed(self) -> str:
        """What to say of a container the limit killed."""
        return f"{MEMORY_KILLED}: {self.line()}" if self.lowered else MEMORY_KILLED


_machine: int | None = None


class MemoryUnreadableError(SandboxError):
    """Neither the kernel nor Docker's daemon said how much memory the machine has, so no
    container can be given a limit."""


def forget() -> None:
    """Drop what was read of the machine, so the next limit reads it again."""
    global _machine
    _machine = None


def _read(ask: Callable[..., str] | None) -> int | None:
    try:
        for line in MEMINFO.read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) << 10
    except (OSError, ValueError, IndexError):
        pass
    if ask is None:
        return None
    try:
        return int(ask("info", "--format", "{{.MemTotal}}", timeout=10).strip())
    except (SandboxError, ValueError):
        return None


def machine_memory(ask: Callable[..., str] | None = None) -> int | None:
    """The machine's total memory in bytes: the kernel's figure on Linux, else what Docker's
    daemon says it has, which is the machine or its virtual machine. It is read once per
    process; None when neither says, and then it is read again next time."""
    global _machine
    if _machine is None:
        _machine = _read(ask)
    return _machine


def loop_shares_memory() -> bool:
    """Whether the worker loop shares memory with the containers: not on Docker Desktop, where
    the containers are in a virtual machine and the loop is outside it."""
    return PLATFORM not in DESKTOP


def reserve_for(slots: int, together: bool = True) -> int:
    """The bytes that stay free for what runs beside `slots` sandbox containers at once."""
    base = RESERVE if together else RESERVE - LOOP_MIB * MIB
    return base + max(slots - 1, 0) * SLOT_MIB * MIB


def limit_for(wanted: str, machine: int, together: bool = True) -> MemoryLimit:
    """The limit for a container whose environment asks for `wanted`, on a machine with `machine`
    bytes: the lower of the two, with what the machine can spare cut down to a whole STEP and
    never under FLOOR. `together` says the worker loop and its gateway share the memory."""
    asked = size_of(wanted)
    reserve = RESERVE if together else RESERVE - LOOP_MIB * MIB
    spare = max((machine - reserve) // STEP * STEP, FLOOR)
    return MemoryLimit(asked, min(asked, spare), machine, wanted)


def limit_now(wanted: str, ask: Callable[..., str] | None = None) -> MemoryLimit:
    """The limit for a container started now. Raises MemoryUnreadableError when the machine's
    memory cannot be read."""
    machine = machine_memory(ask)
    if machine is None:
        raise MemoryUnreadableError("the machine's memory could not be read")
    return limit_for(wanted, machine, loop_shares_memory())

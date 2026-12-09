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
On Docker Desktop the daemon and the containers share a virtual machine and the loop runs
outside it, so when only Docker's daemon gave the machine's memory the loop's 600 is left out.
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
RESERVE = (OS_MIB + DOCKER_MIB + LOOP_MIB + HOLDER_MIB) * MIB
FLOOR = 512 * MIB
STEP = 128 * MIB
SIZE = re.compile(r"(\d+)([bkmg]?)", re.IGNORECASE)
UNITS = {"": 1, "b": 1, "k": 1 << 10, "m": MIB, "g": GIB}
MEMINFO = Path("/proc/meminfo")
MEMORY_KILLED = "killed by the memory limit"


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
    given, `machine` the machine's total memory, None when it could not be read."""

    wanted: int
    applied: int
    machine: int | None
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
        if self.machine is None:
            return (
                f"limit lowered from {shown(self.wanted)} to {shown(self.applied)} because the "
                "machine's memory could not be read"
            )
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
_beside = True
_warned = False


def forget() -> None:
    """Drop what was read of the machine, so the next limit reads it again."""
    global _machine, _beside, _warned
    _machine, _beside, _warned = None, True, False


def _read(ask: Callable[..., str] | None) -> tuple[int | None, bool]:
    """The machine's memory, and whether the worker loop runs on the same memory as the
    containers: it does when the kernel says so, and does not when only Docker's daemon does,
    because then the daemon is in a virtual machine of its own and the loop is outside it."""
    try:
        for line in MEMINFO.read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) << 10, True
    except (OSError, ValueError, IndexError):
        pass
    if ask is None:
        return None, True
    try:
        return int(ask("info", "--format", "{{.MemTotal}}", timeout=10).strip()), False
    except (SandboxError, ValueError):
        return None, True


def machine_memory(ask: Callable[..., str] | None = None) -> int | None:
    """The machine's total memory in bytes: the kernel's figure on Linux, else what Docker's
    daemon says it has, which is the machine or its virtual machine. It is read once per
    process; None, with one warning, when neither says, and then it is read again next time."""
    global _machine, _beside, _warned
    if _machine is None:
        _machine, _beside = _read(ask)
        if _machine is None and ask is not None and not _warned:
            _warned = True
            print(
                "relay: the machine's memory could not be read, so containers get the least "
                f"memory ({shown(FLOOR)}) until it can",
                file=sys.stderr,
            )
    return _machine


def limit_for(wanted: str, machine: int | None, beside: bool = True) -> MemoryLimit:
    """The limit for a container whose environment asks for `wanted`, on a machine with `machine`
    bytes: the lower of the two, with what the machine can spare cut down to a whole STEP and
    never under FLOOR. A machine that is not known gives FLOOR. `beside` says the worker loop
    and its gateway share the memory, which a virtual machine of Docker's own leaves out."""
    asked = size_of(wanted)
    if machine is None:
        return MemoryLimit(asked, min(asked, FLOOR), None, wanted)
    spare = max((machine - (RESERVE if beside else RESERVE - LOOP_MIB * MIB)) // STEP * STEP, FLOOR)
    return MemoryLimit(asked, min(asked, spare), machine, wanted)


def limit_now(wanted: str, ask: Callable[..., str] | None = None) -> MemoryLimit:
    machine = machine_memory(ask)
    return limit_for(wanted, machine, _beside)

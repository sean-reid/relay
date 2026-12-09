"""How much memory a sandbox's container may have: what its environment asks for, or less when
the machine cannot give it.

A container can ask for more than the machine has, and a candidate that allocates until the
kernel's own out-of-memory killer acts takes the worker loop, the gateway and Docker with it
before the container's limit applies. So the limit is the machine's total memory less a reserve
for what runs beside the sandbox, when that is lower than the environment's own figure. The
containers get no swap (the limit and the swap limit are equal), so swap on the host does not
change this.

The reserve covers what runs at the same time as one sandbox container: the operating system,
Docker's daemon and its container runtime (about 270 MiB, with 14 MiB for each container's
shim), the worker loop with its gateway (its resident size peaks at the figure in LOOP_MIB),
and the gateway's holder container, which Docker limits to 128 MiB.
"""

import re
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

    def killed(self) -> str:
        """What to say of a container the limit killed."""
        base = MEMORY_KILLED
        if not self.lowered or self.machine is None:
            return base
        return (
            f"{base} ({shown(self.applied)}, all this machine can give of its "
            f"{shown(self.machine)}; the environment allows {shown(self.wanted)}, so a machine "
            "with more memory would help)"
        )


def machine_memory(ask: Callable[..., str] | None = None) -> int | None:
    """The machine's total memory in bytes: the kernel's figure on Linux, else what Docker's
    daemon says it has, which is the machine or its virtual machine. None when neither says."""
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


def limit_for(wanted: str, machine: int | None) -> MemoryLimit:
    """The limit for a container whose environment asks for `wanted`, on a machine with `machine`
    bytes: the lower of the two, though never under FLOOR."""
    asked = size_of(wanted)
    if machine is None:
        return MemoryLimit(asked, asked, None, wanted)
    return MemoryLimit(asked, min(asked, max(machine - RESERVE, FLOOR)), machine, wanted)


def limit_now(wanted: str, ask: Callable[..., str] | None = None) -> MemoryLimit:
    return limit_for(wanted, machine_memory(ask))

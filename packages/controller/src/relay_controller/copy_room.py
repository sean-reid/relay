"""The room a check's copy of a tree needs, and what making the copy took."""

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

MARGIN = 64 << 20
PREFIX = "relay-copy: "


@dataclass(frozen=True)
class Size:
    entries: int
    bytes: int
    allocated: int


@dataclass(frozen=True)
class Took:
    """One copy: its source's size, the seconds it took, and the free bytes of its directory
    before and after."""

    size: Size
    seconds: float
    free_before: int
    free_after: int
    directory: Path

    def line(self) -> str:
        return (
            f"{self.seconds:.2f}s entries {self.size.entries} bytes {self.size.bytes} "
            f"free_before {self.free_before} free_after {self.free_after} "
            f"directory {self.directory}"
        )


def measure(tree: Path) -> Size:
    """The entries under `tree`, their file bytes, and the bytes the disk allocates to them."""
    entries = total = allocated = 0
    pending = [tree]
    while pending:
        with os.scandir(pending.pop()) as listing:
            for entry in listing:
                info = entry.stat(follow_symlinks=False)
                entries += 1
                allocated += info.st_blocks * 512
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
                elif stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
    return Size(entries, total, allocated)


def free(directory: Path) -> int:
    return shutil.disk_usage(directory).free


def needed(size: Size) -> int:
    return max(size.bytes, size.allocated) + MARGIN


def head_log(log: Path, line: str) -> None:
    """Put the copy's line at the top of `log`, where a container's own preface goes."""
    log.write_bytes(f"{PREFIX}{line}\n".encode() + log.read_bytes())


def shortage(directory: Path, available: int, wanted: int) -> str:
    return f"{directory} has {available} bytes free and the copy of the tree needs {wanted} bytes"

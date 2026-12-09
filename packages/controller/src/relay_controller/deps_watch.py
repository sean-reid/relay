"""Watching the folder a fetch or an install writes into while its container runs."""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

INTERVAL_SECONDS = 0.5


def measure(root: Path, max_bytes: int, max_entries: int) -> tuple[int, int]:
    """The bytes (the larger of apparent and allocated size) and entries under `root`, counted
    only until either limit is passed."""
    size, count = 0, 0
    pending = [root]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    count += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    size += (
                        max(info.st_size, info.st_blocks * 512)
                        if entry.is_file(follow_symlinks=False)
                        else 0
                    )
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    if size > max_bytes or count > max_entries:
                        return size, count
        except OSError:
            continue
    return size, count


@dataclass
class FolderWatch:
    """Ends a container that writes more than `max_bytes` or `max_entries` into `target`, or that
    leaves the disk under `reserve` bytes free."""

    target: Path
    max_bytes: int
    max_entries: int
    reserve: int
    interval: float = INTERVAL_SECONDS

    def check(self) -> str:
        try:
            free = shutil.disk_usage(self.target).free
        except OSError:
            free = self.reserve
        if free < self.reserve:
            return f"the disk had under {self.reserve >> 20} MiB free"
        size, count = measure(self.target, self.max_bytes, self.max_entries)
        if size > self.max_bytes:
            return f"it wrote over {self.max_bytes >> 20} MiB"
        if count > self.max_entries:
            return f"it wrote over {self.max_entries} files and directories"
        return ""

"""Replay patterns that would hide every difference, read against the golden file."""

import re
from pathlib import Path

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter

MAX_GOLDEN_BYTES = 1 << 20


def _golden_lines(directory: Path, held_out: str) -> dict[str, list[str]]:
    root = directory / held_out
    found: dict[str, list[str]] = {}
    if not root.is_dir() or root.is_symlink():
        return found
    for path in sorted(root.rglob("*")):
        if "golden" not in path.name or path.is_symlink() or not path.is_file():
            continue
        if path.stat().st_size > MAX_GOLDEN_BYTES:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        found[path.relative_to(root).as_posix()] = [line for line in text.splitlines() if line]
    return found


def replay_warnings(directory: Path, acceptance: AcceptanceManifest) -> list[str]:
    """A warning for each normalize or known_diffs pattern that matches every line of a golden
    file held out with its check."""
    warnings: list[str] = []
    for check in acceptance.checks:
        patterns = (*check.normalize, *check.known_diffs)
        if check.adapter is not CheckAdapter.COMMAND or check.held_out is None or not patterns:
            continue
        for name, lines in _golden_lines(directory, check.held_out).items():
            warnings += [
                f"check {check.id} has the pattern {pattern} that matches every line of "
                f"{name}, so the replay would compare nothing"
                for pattern in patterns
                if lines and all(re.search(pattern, line) for line in lines)
            ]
    return warnings

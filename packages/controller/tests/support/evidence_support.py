"""Reading back the note a stored check log ends with."""

from pathlib import Path

PREFIX = "relay: evidence: "


def noted(log: Path) -> str | None:
    last = log.read_text(errors="replace").rstrip("\n").rpartition("\n")[2]
    return last.removeprefix(PREFIX) if last.startswith(PREFIX) else None

"""Reading back the note a stored check log ends with."""

import re
from pathlib import Path

PREFIX = "relay: evidence: "
FAILED = "failed: "


def noted(log: Path) -> str | None:
    """The note the log ends with, whether it only warns or says the check failed."""
    last = log.read_text(errors="replace").rstrip("\n").rpartition("\n")[2]
    return last.removeprefix(PREFIX).removeprefix(FAILED) if last.startswith(PREFIX) else None


def refused(log: Path) -> bool:
    """Whether the note the log ends with says the check failed."""
    last = log.read_text(errors="replace").rstrip("\n").rpartition("\n")[2]
    return last.startswith(PREFIX + FAILED)


def node_log(name: str) -> bytes:
    """A stored `node --test` log. The report's marks are kept as \\uXXXX in the file."""
    text = (Path(__file__).parent.parent / "evidence_logs" / f"node_{name}.log").read_text()
    return re.sub(r"\\u([0-9a-f]{4})", lambda found: chr(int(found.group(1), 16)), text).encode()

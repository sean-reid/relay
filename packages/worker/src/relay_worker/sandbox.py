"""Where an agent session runs. The implementation owns isolation; the worker owns the contract."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

IN_DIR = "/relay/in"
OUT_DIR = "/relay/out"
TOKEN_FILE = "attempt-token"
# The agent's last tool calls, and the length it cuts each argument to.
PROGRESS_FILE = "progress.json"
RAW_ARGUMENT = 1000


class Sandbox(Protocol):
    def run(
        self,
        argv: Sequence[str],
        tree: Path,
        *,
        env: Mapping[str, str],
        files: Mapping[str, Path],
        out: Path,
        gateway_port: int | None,
        timeout_seconds: float,
        log: Path,
    ) -> int | None: ...

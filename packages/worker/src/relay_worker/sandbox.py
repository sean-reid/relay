"""Where an agent session runs. The implementation owns isolation; the worker owns the contract."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

IN_DIR = "/relay/in"
OUT_DIR = "/relay/out"
TOKEN_FILE = "attempt-token"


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

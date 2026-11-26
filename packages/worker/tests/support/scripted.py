"""A sandbox stand-in that runs a function, and helpers over what a worker leaves behind."""

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from relay_controller.worker import Assignment
from relay_gateway.serve import Serving

REPORT: dict[str, Any] = {
    "status": "candidate",
    "summary": "Added the reach notes.",
    "checks_claimed": [],
    "uncertainties": ["did not run the formatter"],
    "proposed_decisions": [],
    "next_context": "",
}

Behavior = Callable[[Path, Path], int | None]


class ScriptedSandbox:
    """Runs a function in place of the process, with what a real sandbox would hand it."""

    def __init__(self, behavior: Behavior) -> None:
        self.behavior = behavior
        self.calls: list[dict[str, Any]] = []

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
    ) -> int | None:
        self.calls.append(
            {
                "argv": list(argv),
                "env": dict(env),
                "files": {name: path.read_bytes() for name, path in files.items()},
                "gateway_port": gateway_port,
                "timeout_seconds": timeout_seconds,
                "log": log,
                "empty_out": not any(out.iterdir()),
            }
        )
        log.write_text("process output\n")
        return self.behavior(tree, out)


def writes(report: object = REPORT, *, exit_status: int | None = 0) -> Behavior:
    def behave(tree: Path, out: Path) -> int | None:
        (tree / "src/reach.txt").write_text("reach: three places\n")
        (out / "session.json").write_text(json.dumps({"turns": 4, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(report))
        return exit_status

    return behave


def head(tree: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def revoked(gateway: Serving, sandbox: ScriptedSandbox) -> bool:
    token = sandbox.calls[0]["env"]["RELAY_ATTEMPT_TOKEN"]
    return gateway.gateway.credentials.resolve(token, gateway.gateway.clock()) is None


def evidence_of(tmp_path: Path, assignment: Assignment) -> dict[str, Any]:
    path = tmp_path / "evidence" / "run-1" / f"{assignment.task.id}-{assignment.attempt_id}.json"
    found: dict[str, Any] = json.loads(path.read_text())
    return found

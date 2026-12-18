"""A sandbox stand-in that runs a function, and helpers over what a worker leaves behind."""

import json
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from relay_controller.worker import Assignment
from relay_gateway.serve import Serving
from relay_store.evidence import evidence_name
from relay_worker.sandbox import TOKEN_FILE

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
        self._own = threading.local()

    @property
    def current(self) -> dict[str, Any]:
        """The call this thread is running, which `calls[-1]` is not once calls overlap."""
        found: dict[str, Any] = self._own.call
        return found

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
        token = out / TOKEN_FILE
        self._own.call = call = {
            "argv": list(argv),
            "token": token.read_text(),
            "env": dict(env),
            "files": {name: path.read_bytes() for name, path in files.items()},
            "gateway_port": gateway_port,
            "timeout_seconds": timeout_seconds,
            "log": log,
            "empty_out": not any(path != token for path in out.iterdir()),
        }
        self.calls.append(call)
        log.write_text("process output\n")
        return self.behavior(tree, out)


def writes(report: object = REPORT, *, exit_status: int | None = 0) -> Behavior:
    def behave(tree: Path, out: Path) -> int | None:
        (tree / "src/reach.txt").write_text("reach: three places\n")
        (out / "session.json").write_text(json.dumps({"turns": 4, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(report))
        return exit_status

    return behave


def agent_answers(command: str, report: dict[str, Any]) -> Callable[[dict[str, Any]], Any]:
    """A provider script: run `command` in Bash, then answer with `report`, then say done."""

    def answer(body: dict[str, Any]) -> list[dict[str, Any]]:
        turns = sum(message["role"] == "assistant" for message in body["messages"])
        if turns == 0:
            return [
                {"type": "text", "text": "Writing the notes."},
                {
                    "type": "tool_use",
                    "id": "toolu_fake01",
                    "name": "Bash",
                    "input": {"command": command},
                },
            ]
        if turns == 1:
            (name,) = [tool["name"] for tool in body["tools"] if "StructuredOutput" in tool["name"]]
            return [{"type": "tool_use", "id": "toolu_fake02", "name": name, "input": report}]
        return [{"type": "text", "text": "Done."}]

    return answer


def head(tree: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def revoked(gateway: Serving, sandbox: ScriptedSandbox) -> bool:
    token = sandbox.calls[0]["token"]
    return gateway.gateway.credentials.resolve(token, gateway.gateway.clock()) is None


def evidence_path(tmp_path: Path, assignment: Assignment, suffix: str) -> Path:
    name = evidence_name(f"{assignment.task.id}-{assignment.attempt_id}")
    return tmp_path / "evidence" / evidence_name(assignment.run_id) / f"{name}{suffix}"


def evidence_of(tmp_path: Path, assignment: Assignment) -> dict[str, Any]:
    path = evidence_path(tmp_path, assignment, ".json")
    found: dict[str, Any] = json.loads(path.read_text())
    return found

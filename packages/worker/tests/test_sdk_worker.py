"""SdkWorker against a scripted sandbox, with the real gateway launcher behind it."""

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.results import ResultStatus, TaskResult
from relay_gateway.admission import AttemptBinding
from relay_gateway.serve import Serving
from relay_worker import DEFAULT_ROUTES, Report, Route, RouteError, SdkWorker
from relay_worker.models import AssignmentFile
from relay_worker.sdk_worker import AGENT_MAIN

USD = 10**9
REPORT: dict[str, Any] = {
    "status": "candidate",
    "summary": "Added the reach notes.",
    "artifacts": [],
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


def _writes(report: object = REPORT, *, exit_status: int | None = 0) -> Behavior:
    def behave(tree: Path, out: Path) -> int | None:
        (tree / "src/reach.txt").write_text("reach: three places\n")
        (out / "session.json").write_text(json.dumps({"turns": 4, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(report))
        return exit_status

    return behave


def _head(tree: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _revoked(gateway: Serving, sandbox: ScriptedSandbox) -> bool:
    token = sandbox.calls[0]["env"]["RELAY_ATTEMPT_TOKEN"]
    return gateway.gateway.credentials.resolve(token, gateway.gateway.clock()) is None


def _evidence(tmp_path: Path, assignment: Assignment) -> dict[str, Any]:
    path = tmp_path / "evidence" / "run-1" / f"{assignment.task.id}-{assignment.attempt_id}.json"
    found: dict[str, Any] = json.loads(path.read_text())
    return found


def test_a_candidate_is_committed_and_the_attempt_is_recorded(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    sandbox = ScriptedSandbox(_writes())
    result = make_worker(sandbox).work(assignment)

    assert result.status is ResultStatus.CANDIDATE
    assert result.summary == REPORT["summary"]
    assert result.uncertainties == ("did not run the formatter",)
    assert result.candidate_commit is not None
    shown = subprocess.run(
        ["git", "-C", str(assignment.tree), "show", "--name-only", "--format=%s", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert shown[0] == f"{assignment.task.id}: Added the reach notes."
    assert "src/reach.txt" in shown

    (call,) = sandbox.calls
    assert call["argv"] == ["python", "/relay/in/agent_main.py"]
    assert list(call["env"]) == ["RELAY_ATTEMPT_TOKEN"]
    assert call["env"]["RELAY_ATTEMPT_TOKEN"].startswith("relay-")
    assert (call["gateway_port"], call["timeout_seconds"], call["empty_out"]) == (
        gateway.port,
        3600,
        True,
    )
    assert call["files"]["agent_main.py"] == AGENT_MAIN.read_bytes()
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    assert sent.goal == assignment.task.goal
    assert sent.brief == assignment.brief
    assert sent.feedback == assignment.feedback
    assert sent.writable_paths == assignment.task.writable_paths
    assert (sent.model, sent.effort) == ("claude-sonnet-5-5", "medium")
    assert (sent.max_output_tokens, sent.max_turns) == (16_000, 60)
    assert sent.result_schema == Report.model_json_schema()
    assert "candidate_commit" not in sent.result_schema["properties"]
    assert _revoked(gateway, sandbox)

    evidence = _evidence(tmp_path, assignment)
    assert evidence["outcome"] == "candidate"
    assert evidence["commit"] == result.candidate_commit
    assert (evidence["model"], evidence["effort"], evidence["turns"]) == (
        "claude-sonnet-5-5",
        "medium",
        4,
    )
    assert (evidence["requests"], evidence["ledger_nanos"]) == (0, 0)
    assert evidence["log"].endswith(f"{assignment.task.id}-{assignment.attempt_id}.log")


def test_limits_come_from_the_manifest_and_the_month_parameter(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    manifest: Any,
) -> None:
    seen: dict[str, int] = {}

    def behave(tree: Path, out: Path) -> int | None:
        binding = AttemptBinding(
            run_id="run-1",
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            month="2026-11",
            model="claude-sonnet-5-5",
            max_output_tokens=16_000,
        )
        for name, scope in zip(("month", "run", "task", "attempt"), binding.scopes, strict=True):
            seen[name] = gateway.ledger.allowance(scope).limit
        return 1

    with pytest.raises(WorkerCrashError):
        make_worker(ScriptedSandbox(behave)).work(assignment)
    assert seen == {"month": 50 * USD, "run": 5 * USD, "task": USD, "attempt": USD}


def test_a_blocked_result_is_returned_without_a_commit(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    commit: Any,
    tmp_path: Path,
) -> None:
    report = REPORT | {"status": "blocked", "summary": "The API name needs a decision."}
    sandbox = ScriptedSandbox(_writes(report))
    before = _head(assignment.tree)
    result = make_worker(sandbox).work(assignment)
    assert (result.status, result.candidate_commit) == (ResultStatus.BLOCKED, None)
    assert _head(assignment.tree) == before
    assert _revoked(gateway, sandbox)
    assert _evidence(tmp_path, assignment)["outcome"] == "blocked"


def _no_result(tree: Path, out: Path) -> int | None:
    return 0


def _oversized(tree: Path, out: Path) -> int | None:
    (out / "result.json").write_text(json.dumps(REPORT | {"summary": "x" * (2 << 20)}))
    return 0


def _invalid(tree: Path, out: Path) -> int | None:
    (out / "result.json").write_text(json.dumps(REPORT | {"status": "done"}))
    return 0


def _extra_field(tree: Path, out: Path) -> int | None:
    (out / "result.json").write_text(json.dumps(REPORT | {"candidate_commit": "a" * 40}))
    return 0


def _not_json(tree: Path, out: Path) -> int | None:
    (out / "result.json").write_bytes(b"\xff{not json")
    return 0


def _a_link(tree: Path, out: Path) -> int | None:
    (out / "elsewhere.json").write_text(json.dumps(REPORT))
    (out / "result.json").symlink_to(out / "elsewhere.json")
    return 0


def _non_zero(tree: Path, out: Path) -> int | None:
    (out / "session.json").write_text(json.dumps({"errors": ["credit balance too low"]}))
    (out / "result.json").write_text(json.dumps(REPORT))
    return 3


def _timed_out(tree: Path, out: Path) -> int | None:
    return None


@pytest.mark.parametrize(
    ("behavior", "message"),
    [
        (_no_result, "result.json is missing"),
        (_oversized, "is larger than"),
        (_invalid, "result.json is invalid"),
        (_extra_field, "result.json is invalid"),
        (_not_json, "result.json is invalid"),
        (_a_link, "result.json is missing"),
        (_non_zero, "status 3: credit balance too low"),
        (_timed_out, "killed after 3600 seconds"),
    ],
)
def test_a_missing_bad_or_failed_run_is_a_crash_and_the_credential_is_revoked(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    tmp_path: Path,
    behavior: Behavior,
    message: str,
) -> None:
    sandbox = ScriptedSandbox(behavior)
    with pytest.raises(WorkerCrashError, match=message):
        make_worker(sandbox).work(assignment)
    assert _revoked(gateway, sandbox)
    evidence = _evidence(tmp_path, assignment)
    assert evidence["outcome"] == "crashed"
    assert message in evidence["detail"]
    assert evidence["commit"] is None


def test_a_failed_commit_is_a_crash_and_the_credential_is_revoked(
    gateway: Serving, assignment: Assignment, manifest: Any, tmp_path: Path
) -> None:
    def refuse(tree: Path, message: str) -> str:
        raise OSError("disk full")

    worker = SdkWorker(
        ScriptedSandbox(_writes()),
        gateway,
        refuse,
        budget=manifest.budget,
        execution=manifest.execution,
        month_limit_usd=Decimal("10"),
        evidence_dir=tmp_path / "evidence",
    )
    with pytest.raises(OSError, match="disk full"):
        worker.work(assignment)
    assert _evidence(tmp_path, assignment)["outcome"] == "crashed"


def test_a_model_the_catalog_does_not_price_is_refused(
    make_worker: Callable[..., SdkWorker],
) -> None:
    routes = {
        "standard-code@1": Route(
            model="not-a-model", effort="medium", max_output_tokens=1, max_turns=1
        )
    }
    with pytest.raises(RouteError, match="not-a-model"):
        make_worker(ScriptedSandbox(_writes()), routes=routes)


def test_an_effort_the_model_does_not_offer_is_refused(
    make_worker: Callable[..., SdkWorker],
) -> None:
    route = DEFAULT_ROUTES["standard-code@1"].model_copy(update={"effort": "extreme"})
    with pytest.raises(RouteError, match="extreme"):
        make_worker(ScriptedSandbox(_writes()), routes={"standard-code@1": route})


def test_a_task_with_no_route_never_reaches_the_sandbox(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    sandbox = ScriptedSandbox(_writes())
    worker = make_worker(
        sandbox, routes={"grounded-writing@1": DEFAULT_ROUTES["grounded-writing@1"]}
    )
    with pytest.raises(RouteError, match="standard-code@1"):
        worker.work(assignment)
    assert sandbox.calls == []


def test_the_default_routes_cover_both_fixture_policies() -> None:
    assert set(DEFAULT_ROUTES) == {"standard-code@1", "grounded-writing@1"}
    assert {route.model for route in DEFAULT_ROUTES.values()} == {"claude-sonnet-5-5"}
    assert {route.effort for route in DEFAULT_ROUTES.values()} == {"medium"}


def test_the_report_is_a_task_result_without_its_commit() -> None:
    assert set(Report.model_fields) == set(TaskResult.model_fields) - {"candidate_commit"}
    for name, field in Report.model_fields.items():
        assert field.annotation == TaskResult.model_fields[name].annotation

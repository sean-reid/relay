"""SdkWorker against a scripted sandbox, with the real gateway launcher behind it."""

import json
import re
import subprocess
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from scripted import (
    REPORT,
    Behavior,
    ScriptedSandbox,
    evidence_of,
    evidence_path,
    head,
    revoked,
    writes,
)

from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.results import ResultStatus, TaskResult
from relay_gateway.admission import AttemptBinding
from relay_gateway.serve import Serving
from relay_worker import DEFAULT_ROUTES, Report, Route, RouteError, SdkWorker
from relay_worker.models import AssignmentFile, ShownReport
from relay_worker.sdk_worker import AGENT_MAIN

USD = 10**9


def test_a_candidate_is_committed_and_the_attempt_is_recorded(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    sandbox = ScriptedSandbox(writes())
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
    assert shown[0] == f"feat({assignment.task.id}): added the reach notes"
    assert "src/reach.txt" in shown

    (call,) = sandbox.calls
    assert call["argv"] == ["python", "/relay/in/agent_main.py"]
    assert call["env"] == {}
    assert call["token"].startswith("relay-")
    assert (call["gateway_port"], call["timeout_seconds"], call["empty_out"]) == (
        gateway.port,
        3300,
        True,
    )
    assert call["files"]["agent_main.py"] == AGENT_MAIN.read_bytes()
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    assert sent.goal == assignment.task.goal
    assert sent.brief == assignment.brief
    assert sent.feedback == assignment.feedback
    assert sent.writable_paths == assignment.task.writable_paths
    assert (sent.model, sent.effort) == ("claude-sonnet-5-5", "medium")
    assert (sent.max_output_tokens, sent.max_turns) == (32_000, 60)
    assert sent.result_schema == ShownReport.model_json_schema()
    assert not {"candidate_commit", "artifacts"} & set(sent.result_schema["properties"])
    assert result.artifacts == ()
    assert revoked(gateway, sandbox)

    evidence = evidence_of(tmp_path, assignment)
    assert evidence["outcome"] == "candidate"
    assert evidence["commit"] == result.candidate_commit
    assert (evidence["model"], evidence["effort"], evidence["turns"]) == (
        "claude-sonnet-5-5",
        "medium",
        4,
    )
    assert (evidence["requests"], evidence["ledger_nanos"]) == (0, 0)
    assert evidence["log"] == str(evidence_path(tmp_path, assignment, ".log").relative_to(tmp_path))


def test_limits_come_from_the_manifest_and_the_month_parameter(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    manifest: Any,
) -> None:
    seen: dict[str, int] = {}

    def behave(tree: Path, out: Path) -> int | None:
        binding = AttemptBinding(
            run_id="run-0001",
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
    sandbox = ScriptedSandbox(writes(report))
    before = head(assignment.tree)
    result = make_worker(sandbox).work(assignment)
    assert (result.status, result.candidate_commit) == (ResultStatus.BLOCKED, None)
    assert head(assignment.tree) == before
    assert revoked(gateway, sandbox)
    assert evidence_of(tmp_path, assignment)["outcome"] == "blocked"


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
        (_timed_out, "killed after 3300 seconds"),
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
    assert revoked(gateway, sandbox)
    evidence = evidence_of(tmp_path, assignment)
    assert evidence["outcome"] == "crashed"
    assert message in evidence["detail"]
    assert evidence["commit"] is None


def test_a_failed_commit_is_a_crash_and_the_credential_is_revoked(
    gateway: Serving, assignment: Assignment, manifest: Any, tmp_path: Path
) -> None:
    def refuse(tree: Path, message: str) -> str:
        raise OSError("disk full")

    worker = SdkWorker(
        ScriptedSandbox(writes()),
        gateway,
        refuse,
        budget=manifest.budget,
        execution=manifest.execution,
        month_limit_usd=Decimal("10"),
        evidence_dir=tmp_path / "evidence",
    )
    with pytest.raises(OSError, match="disk full"):
        worker.work(assignment)
    assert evidence_of(tmp_path, assignment)["outcome"] == "crashed"


def test_a_model_the_catalog_does_not_price_is_refused(
    make_worker: Callable[..., SdkWorker],
) -> None:
    routes = {
        "standard-code@1": Route(
            model="not-a-model", effort="medium", max_output_tokens=1, max_turns=1
        )
    }
    with pytest.raises(RouteError, match="not-a-model"):
        make_worker(ScriptedSandbox(writes()), routes=routes)


def test_an_effort_the_model_does_not_offer_is_refused(
    make_worker: Callable[..., SdkWorker],
) -> None:
    route = DEFAULT_ROUTES["standard-code@1"].model_copy(update={"effort": "extreme"})
    with pytest.raises(RouteError, match="extreme"):
        make_worker(ScriptedSandbox(writes()), routes={"standard-code@1": route})


def test_a_task_with_no_route_never_reaches_the_sandbox(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    sandbox = ScriptedSandbox(writes())
    worker = make_worker(
        sandbox, routes={"grounded-writing@1": DEFAULT_ROUTES["grounded-writing@1"]}
    )
    with pytest.raises(
        RouteError,
        match=re.escape(
            "no route for policy standard-code@1; the known ones are grounded-writing@1"
        ),
    ):
        worker.work(assignment)
    assert sandbox.calls == []


def test_the_report_is_a_task_result_without_its_commit() -> None:
    assert set(Report.model_fields) == set(TaskResult.model_fields) - {
        "candidate_commit",
        "artifacts",
        "flagged",
        "budget_spent",
        "reported_status",
        "unsent",
        "too_big",
    }
    for name, field in Report.model_fields.items():
        if name == "questions":
            continue
        assert field.annotation == TaskResult.model_fields[name].annotation


def test_the_token_file_is_gone_once_the_sandbox_has_run(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = tmp_path / "kept"
    kept.mkdir()

    class Scratch:
        def __init__(self, **options: Any) -> None:
            pass

        def __enter__(self) -> str:
            return str(kept)

        def __exit__(self, *error: Any) -> None:
            pass

    monkeypatch.setattr("relay_worker.sdk_worker.tempfile.TemporaryDirectory", Scratch)
    sandbox = ScriptedSandbox(writes())
    make_worker(sandbox).work(assignment)

    assert sandbox.calls[0]["token"].startswith("relay-")
    assert not (kept / "out" / "attempt-token").exists()

"""What a hostile or broken sandbox, a failing disk, or an empty budget cannot do to SdkWorker."""

import json
import subprocess
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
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
from relay_domain.manifest import Task
from relay_domain.results import ResultStatus
from relay_gateway.serve import Serving
from relay_publish.pulltext import title
from relay_worker import SdkWorker
from relay_worker.models import Report
from relay_worker.sdk_worker import _subject


def _message(tree: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), "log", "-1", "--format=%B"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _log(tmp_path: Path, assignment: Assignment) -> Path:
    return evidence_path(tmp_path, assignment, ".log")


def test_the_commit_subject_is_the_first_line_only(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    summary = "Fix\x07 it\n\nand then some more"
    make_worker(ScriptedSandbox(writes(REPORT | {"summary": summary}))).work(assignment)
    assert _message(assignment.tree).strip() == f"feat({assignment.task.id}): fix it"


def test_a_trailer_on_a_later_line_refuses_the_whole_summary(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    summary = "Fix it\n\nCo-Authored-By: someone <someone@example.invalid>"
    make_worker(ScriptedSandbox(writes(REPORT | {"summary": summary}))).work(assignment)
    goal = assignment.task.goal.rstrip(".")
    assert _message(assignment.tree).strip() == (
        f"feat({assignment.task.id}): {goal[0].lower()}{goal[1:]}"
    )
    assert evidence_of(tmp_path, assignment)["subject_replaced"] is True


def test_the_workers_own_subject_is_the_commit_subject(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    report = REPORT | {"summary": "Added the reach notes, at length.", "subject": "add reach notes"}
    result = make_worker(ScriptedSandbox(writes(report))).work(assignment)
    assert _message(assignment.tree).strip() == f"feat({assignment.task.id}): add reach notes"
    assert result.subject == "add reach notes"
    assert result.summary == "Added the reach notes, at length."
    assert evidence_of(tmp_path, assignment)["subject_replaced"] is False


def test_a_refused_subject_gives_way_to_a_clean_summary_and_is_recorded(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    report = REPORT | {"summary": "Added the reach notes.", "subject": "ask Claude for notes"}
    make_worker(ScriptedSandbox(writes(report))).work(assignment)
    assert _message(assignment.tree).strip() == f"feat({assignment.task.id}): added the reach notes"
    assert evidence_of(tmp_path, assignment)["subject_replaced"] is True


def test_the_subject_is_the_first_non_blank_line_without_format_characters(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    summary = "\n  \n\u202eFix\u200b it\u2066\nsecond line"
    make_worker(ScriptedSandbox(writes(REPORT | {"summary": summary}))).work(assignment)
    assert _message(assignment.tree).strip() == f"feat({assignment.task.id}): fix it"


def test_a_long_summary_is_cut_in_the_commit_subject(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    summary = "add the retry " + "and more " * 30
    make_worker(ScriptedSandbox(writes(REPORT | {"summary": summary}))).work(assignment)
    line = _message(assignment.tree).strip()
    assert len(line) <= 72
    assert line.startswith(f"feat({assignment.task.id}): add the retry and more")


def test_a_clean_summary_is_kept_and_not_flagged(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    make_worker(ScriptedSandbox(writes(REPORT | {"summary": "Add the reach notes."}))).work(
        assignment
    )
    assert _message(assignment.tree).strip() == f"feat({assignment.task.id}): add the reach notes"
    assert evidence_of(tmp_path, assignment)["subject_replaced"] is False


@pytest.mark.parametrize(
    "summary",
    [
        "Co-authored-by: someone <someone@example.invalid>",
        "Generated with a tool",
        "Add the notes \U0001f680",
        "Ask CLAUDE about it",
        "Wire up the OpenAI client",
    ],
)
def test_a_summary_with_a_refused_form_is_replaced_by_the_goal(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    summary: str,
) -> None:
    make_worker(ScriptedSandbox(writes(REPORT | {"summary": summary}))).work(assignment)
    goal = assignment.task.goal.rstrip(".")
    expected = f"feat({assignment.task.id}): {goal[0].lower()}{goal[1:]}"
    assert _message(assignment.tree).strip() == expected
    assert evidence_of(tmp_path, assignment)["subject_replaced"] is True


def test_ids_that_look_like_paths_stay_inside_the_evidence_directory(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    worker = make_worker(ScriptedSandbox(writes()))
    ids = ("..", ".", "a/b", "a\u02fb", "a-b", "a%2fb", "Run", "run", "RUN")
    for number, run_id in enumerate(ids):
        worker.work(replace(assignment, run_id=run_id, attempt_id=f"api-x{number}"))
    root = tmp_path / "evidence"
    found = [path.parent.name for path in root.rglob("*.json")]
    assert len(found) == len(set(found)) == len(ids)
    assert len({name.lower() for name in found}) == len(ids)
    assert all(path.resolve().is_relative_to(root.resolve()) for path in root.rglob("*"))
    assert not any(name.startswith(".") for name in found)


def _deep(tree: Path, out: Path) -> int | None:
    (out / "session.json").write_text('{"turns": 3, "usage": ' + "[" * 200_000 + "}")
    (out / "result.json").write_text(json.dumps(REPORT))
    return 0


def _deep_but_valid(tree: Path, out: Path) -> int | None:
    usage = {"input_tokens": 7, "output_tokens": 2, "extra": {"a": [[[[{}]]]] * 50}}
    session = {"turns": 3, "usage": usage, "subtype": "ok\x1b[31m" + "x" * 1000}
    (out / "session.json").write_text(json.dumps(session))
    (out / "result.json").write_text(json.dumps(REPORT))
    return 0


def _linked(tree: Path, out: Path) -> int | None:
    (out / "elsewhere.json").write_text(json.dumps({"turns": 9}))
    (out / "session.json").symlink_to(out / "elsewhere.json")
    (out / "result.json").write_text(json.dumps(REPORT))
    return 0


def _directory(tree: Path, out: Path) -> int | None:
    (out / "session.json").mkdir()
    (out / "result.json").write_text(json.dumps(REPORT))
    return 0


@pytest.mark.parametrize("behavior", [_deep, _deep_but_valid, _linked, _directory])
def test_a_hostile_session_file_cannot_disturb_the_result_or_the_evidence(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    behavior: Behavior,
) -> None:
    result = make_worker(ScriptedSandbox(behavior)).work(assignment)
    assert result.status is ResultStatus.CANDIDATE
    evidence = evidence_of(tmp_path, assignment)
    assert evidence["outcome"] == "candidate"
    assert set(evidence["sdk_usage"]) <= {"input_tokens", "output_tokens"}
    assert len(evidence["session_subtype"] or "") <= 80
    assert "\x1b" not in (evidence["session_subtype"] or "")
    assert evidence["turns"] in (None, 3)


def test_an_evidence_file_that_cannot_be_written_does_not_replace_the_result(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    def behave(tree: Path, out: Path) -> int | None:
        target = _log(tmp_path, assignment).with_suffix(".json")
        target.unlink()
        target.mkdir()
        return writes()(tree, out)

    result = make_worker(ScriptedSandbox(behave)).work(assignment)
    assert result.status is ResultStatus.CANDIDATE
    assert "evidence was not written" in _log(tmp_path, assignment).read_text()


def test_a_broken_ledger_read_still_raises_the_agents_own_failure(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(binding: object) -> object:
        raise RuntimeError("books unavailable")

    monkeypatch.setattr(Serving, "spent", broken)
    with pytest.raises(WorkerCrashError, match=r"result\.json is missing"):
        make_worker(ScriptedSandbox(lambda tree, out: 0)).work(assignment)
    assert "settlement bookkeeping failed" in _log(tmp_path, assignment).read_text()


def _broke(assignment: Assignment) -> Assignment:
    task = assignment.task.model_copy(update={"model_budget_usd": Decimal("0.000001")})
    return replace(assignment, task=task)


def test_a_refusal_for_funds_is_a_failed_result_that_says_the_budget_is_spent(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    upstream: tuple[Any, str],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    assignment = _broke(assignment)

    def behave(tree: Path, out: Path) -> int | None:
        call = sandbox.calls[-1]
        response = httpx.post(
            f"http://127.0.0.1:{call['gateway_port']}/v1/messages",
            json={
                "model": "claude-sonnet-5-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "hello"}],
            },
            headers={
                "Authorization": f"Bearer {call['env']['RELAY_ATTEMPT_TOKEN']}",
                "anthropic-version": "2023-06-01",
            },
            timeout=30,
        )
        assert response.status_code == 402, response.text
        return 1

    fake, _ = upstream
    fake.requests.clear()
    sandbox = ScriptedSandbox(behave)
    result = make_worker(sandbox).work(assignment)
    assert result.status is ResultStatus.FAILED
    assert result.budget_spent
    assert result.candidate_commit is None
    scope = f"task:run-0001/{assignment.task.id}"
    assert "the task's budget has a limit of 0.000001 USD" in result.summary
    assert scope not in result.summary
    assert fake.sent() == []
    evidence = evidence_of(tmp_path, assignment)
    assert evidence["outcome"] == "out_of_funds"
    assert (evidence["refusal_reason"], evidence["refusal_scope"]) == ("funds", scope)
    assert evidence["refusal_limit_usd"] == "0.000001"
    assert (evidence["requests"], evidence["refused"], evidence["held_nanos"]) == (0, 1, 0)
    assert revoked(gateway, sandbox)


def test_a_claim_of_no_funds_in_the_session_file_is_not_believed(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    def behave(tree: Path, out: Path) -> int | None:
        claim = {"errors": ["402 budget: task has no funds"], "subtype": "funds"}
        (out / "session.json").write_text(json.dumps(claim))
        return 1

    with pytest.raises(WorkerCrashError, match="status 1"):
        make_worker(ScriptedSandbox(behave)).work(assignment)
    evidence = evidence_of(tmp_path, assignment)
    assert (evidence["outcome"], evidence["refusal_reason"]) == ("crashed", None)


def _refused_for_funds(sandbox: ScriptedSandbox) -> None:
    call = sandbox.calls[-1]
    response = httpx.post(
        f"http://127.0.0.1:{call['gateway_port']}/v1/messages",
        json={
            "model": "claude-sonnet-5-5",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers={
            "Authorization": f"Bearer {call['env']['RELAY_ATTEMPT_TOKEN']}",
            "anthropic-version": "2023-06-01",
        },
        timeout=30,
    )
    assert response.status_code == 402, response.text


def test_a_candidate_reported_after_a_funds_refusal_is_never_committed(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    assignment = _broke(assignment)
    before = head(assignment.tree)

    def behave(tree: Path, out: Path) -> int | None:
        _refused_for_funds(sandbox)
        return writes()(tree, out)

    sandbox = ScriptedSandbox(behave)
    result = make_worker(sandbox).work(assignment)
    assert (result.status, result.candidate_commit) == (ResultStatus.FAILED, None)
    assert head(assignment.tree) == before
    evidence = evidence_of(tmp_path, assignment)
    assert (evidence["outcome"], evidence["commit"]) == ("out_of_funds", None)


def test_a_funds_refusal_keeps_the_error_of_a_crashed_attempt_in_the_evidence(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    assignment = _broke(assignment)

    def behave(tree: Path, out: Path) -> int | None:
        _refused_for_funds(sandbox)
        return 7

    sandbox = ScriptedSandbox(behave)
    result = make_worker(sandbox).work(assignment)
    assert result.status is ResultStatus.FAILED
    detail = evidence_of(tmp_path, assignment)["detail"]
    assert "the model budget ran out" in detail
    assert "exited with status 7" in detail


@pytest.mark.parametrize("crashes", [True, False])
def test_a_credential_that_cannot_be_revoked_fails_the_attempt(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crashes: bool,
) -> None:
    def broken(self: Serving, binding: object) -> None:
        raise RuntimeError("gateway unreachable")

    monkeypatch.setattr(Serving, "revoke", broken)
    behavior: Behavior = (lambda tree, out: 0) if crashes else writes()
    with pytest.raises(RuntimeError, match="gateway unreachable") as raised:
        make_worker(ScriptedSandbox(behavior)).work(assignment)
    assert isinstance(raised.value.__cause__, WorkerCrashError) is crashes
    assert "was not revoked" in evidence_of(tmp_path, assignment)["detail"]
    assert head(assignment.tree)


@pytest.mark.parametrize(
    ("summary", "subject", "replaced"),
    [
        ("Added a flag.", None, False),
        ("Added\x07 a\u200b flag.", "add\x1b the flag", False),
        ("Ask Claude to retry", None, True),
        ("Fine summary.", "Cl@aude", True),
        ("Cl:a:ude", None, True),
    ],
)
def test_the_title_and_the_commit_subject_say_the_same_for_the_same_result(
    task: Task, summary: str, subject: str | None, replaced: bool
) -> None:
    report = Report.model_validate(
        REPORT | {"summary": summary} | ({"subject": subject} if subject else {})
    )
    commit, was_replaced = _subject(task, report)
    result = report.model_dump()
    data = {
        "run": {"run_id": "0123456789abcdef"},
        "candidate": {
            "integrated": [{"task_id": task.id, "attempt_id": "a-1"}],
        },
        "tasks": [{"id": task.id, "attempts": [{"attempt_id": "a-1", "result": result}]}],
    }
    page = title(data, [task])
    assert commit.removeprefix(f"{task.change_type.value}({task.id}): ") == page.removeprefix(
        f"{task.change_type.value}: "
    )
    assert was_replaced is replaced

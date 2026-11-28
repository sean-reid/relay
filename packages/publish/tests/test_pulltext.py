from typing import Any

from relay_domain.conventional import ChangeType
from relay_domain.manifest import Task, TaskKind
from relay_publish.pulltext import title

RUN = "0123456789abcdef"


def _task(name: str, change: ChangeType = ChangeType.FEAT, goal: str = "Do the thing.") -> Task:
    return Task(
        id=name,
        kind=TaskKind.CODE,
        change_type=change,
        environment="python@1",
        goal=goal,
        writable_paths=("src/**",),
        model_budget_usd="1.00",
        route_policy="standard-code@1",
        acceptance_checks=("unit",),
    )


def _data(*summaries: str) -> dict[str, Any]:
    names = [f"task-{index}" for index in range(len(summaries))]
    tasks = []
    for name, summary in zip(names, summaries, strict=True):
        attempt = {
            "attempt_id": f"{name}-1",
            "result": {"summary": summary},
            "checks": [{"check_id": "unit", "outcome": "passed"}],
            "evidence": {"model": "some-model", "effort": "medium", "ledger_usd": "0.0123"},
        }
        tasks.append({"id": name, "attempts": [attempt]})
    return {
        "run": {
            "run_id": RUN,
            "state": "publishing",
            "version": 7,
            "project_id": "demo",
            "repository": "OWNER/REPO",
            "target_branch": "main",
            "source_commit": "a" * 40,
            "input_revision": "b" * 64,
            "manifest_sha256": "c" * 64,
            "budget_total_usd": "5.00",
            "submitted_at": "2026-11-25T12:00:00+00:00",
            "deadline_at": "2026-12-02T12:00:00+00:00",
        },
        "tasks": [
            {
                **task,
                "kind": "code",
                "depends_on": [],
                "environment": "python@1",
                "route_policy": "standard-code@1",
                "model_budget_usd": "1.00",
                "checks": ["unit"],
                "record": None,
            }
            for task in tasks
        ],
        "candidate": {
            "head": "d" * 40,
            "base_commit": "a" * 40,
            "integrated": [
                {
                    "task_id": name,
                    "attempt_id": f"{name}-1",
                    "candidate_commit": "e" * 40,
                    "head": "d" * 40,
                }
                for name in names
            ],
            "checks": [{"check_id": "unit", "outcome": "passed", "detail": ""}],
        },
        "pull_request": None,
        "inputs": {"files": []},
        "events": [],
    }


def test_one_task_takes_its_type_and_its_summary() -> None:
    found = title(_data("Handle empty input."), [_task("task-0", ChangeType.FIX)])
    assert found == "fix: handle empty input"


def test_a_long_summary_is_cut_to_72_characters() -> None:
    summary = "Rework the upload client so a slow connection retries with backoff and reports it"
    found = title(_data(summary), [_task("task-0")])
    assert len(found) <= 72
    assert found.startswith("feat: rework the upload client")


def test_an_upper_case_start_is_lowered_and_a_period_dropped() -> None:
    assert title(_data("Add a flag."), [_task("task-0")]) == "feat: add a flag"


def test_several_tasks_with_one_type_use_it_and_count() -> None:
    tasks = [_task("task-0", ChangeType.DOCS), _task("task-1", ChangeType.DOCS)]
    assert title(_data("One", "Two"), tasks) == f"docs: 2 tasks from run {RUN[:8]}"


def test_several_tasks_with_mixed_types_are_a_feature() -> None:
    tasks = [_task("task-0", ChangeType.DOCS), _task("task-1", ChangeType.FIX)]
    assert title(_data("One", "Two"), tasks) == f"feat: 2 tasks from run {RUN[:8]}"


def test_a_refused_summary_falls_back_to_the_goal() -> None:
    task = _task("task-0", goal="Document the reach function.")
    assert title(_data("Generated with a tool"), [task]) == "feat: document the reach function"


def test_a_refused_summary_and_a_goal_with_no_words_fall_back_to_the_count() -> None:
    task = _task("task-0", goal=".")
    assert title(_data("Co-authored-by: x"), [task]) == f"feat: 1 task from run {RUN[:8]}"


def test_the_workers_subject_comes_before_its_summary() -> None:
    data = _data("Implemented Duration (add, neg, ordering), parse_iso and format_iso in the crate")
    data["tasks"][0]["attempts"][0]["result"]["subject"] = "add Duration and ISO parsing"
    assert title(data, [_task("task-0")]) == "feat: add Duration and ISO parsing"


def test_a_run_with_no_candidate_falls_back_to_the_goal() -> None:
    data = _data("Add a flag.")
    data["candidate"] = None
    assert title(data, [_task("task-0", goal="Add the flag.")]) == "feat: add the flag"


def test_an_attempt_with_no_result_falls_back_to_the_goal() -> None:
    data = _data("unused")
    data["tasks"][0]["attempts"][0]["result"] = None
    assert title(data, [_task("task-0", goal="Add the flag.")]) == "feat: add the flag"


def test_a_task_never_attempted_falls_back_to_the_goal() -> None:
    data = _data("unused")
    data["tasks"][0]["attempts"] = []
    assert title(data, [_task("task-0", goal="Add the flag.")]) == "feat: add the flag"


def test_the_owners_non_default_type_leads_the_title() -> None:
    task = _task("task-0", ChangeType.REFACTOR)
    assert title(_data("Split the parser."), [task]) == "refactor: split the parser"

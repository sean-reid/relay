from typing import Any

import pytest
from fake_github import TOKEN, FakeGitHub

from relay_domain.conventional import ChangeType
from relay_domain.manifest import Task, TaskKind
from relay_publish import flagging, pulltext
from relay_publish.github_app import GitHubApp
from relay_publish.pulltext import body, title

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


FLAG = {"summary": "Widen the scope", "rationale": "It reads better"}
MOVED = "`main` has moved from `aaaaaaaaaaaa` to `bbbbbbbbbbbb` since this run started."
GITHUB_LIMIT = 65_536
PUNCTUATED = "(a) [b] *c* _d_ `e` #1 @x <y> {z} | ~ & "
LAST = f"The whole run record is in `agentctl report {RUN}`.\n"


def _run(
    count: int, summary: str, goal: str, checks: int = 1, flagged: tuple[int, ...] = ()
) -> tuple[dict[str, Any], list[Task]]:
    data = _data(*[summary] * count)
    for index, entry in enumerate(data["tasks"]):
        attempt = entry["attempts"][0]
        attempt["checks"] = [{"check_id": f"check-{n}", "outcome": "passed"} for n in range(checks)]
        if index in flagged:
            attempt["result"]["flagged"] = [FLAG]
    data["candidate"]["checks"].append({"check_id": "e2e", "outcome": "failed", "detail": "boom"})
    return data, [_task(f"task-{n}", goal=goal) for n in range(count)]


def _fits(text: str) -> None:
    assert len(text) <= GITHUB_LIMIT
    assert len(text.encode()) <= pulltext.MAX_BODY_BYTES
    assert len(text.encode("utf-16-le")) // 2 <= GITHUB_LIMIT


def _kept(text: str) -> None:
    assert text.startswith(MOVED)
    assert flagging.HEADING in text
    assert "- combined, e2e: failed (boom)" in text
    assert text.endswith(LAST)


def _left_out(text: str) -> str:
    return next(line for line in text.splitlines() if line.startswith("Left out"))


def test_the_body_ends_with_the_run_id_and_the_command_that_prints_the_record() -> None:
    data, tasks = _run(2, "Add it.", "Do it.")
    text = body(data, tasks, "")
    assert text.endswith(LAST)
    assert "<details>" not in text
    assert "http" not in text


def test_a_run_of_24_tasks_is_published_whole() -> None:
    data, tasks = _run(24, "Add the reach function. " * 12, "Document it well. " * 10, 4, (3,))
    text = body(data, tasks, MOVED)
    _fits(text)
    _kept(text)
    assert "Left out" not in text
    assert text.count("Goal: ") == 24
    assert text.count("- task-") == 24 * 4 + 24


@pytest.mark.parametrize("count", [24, 400])
@pytest.mark.parametrize("fill", [PUNCTUATED, "café 漢字 " + PUNCTUATED])
def test_long_escaped_text_is_cut_to_fit_and_keeps_what_must_stay(count: int, fill: str) -> None:
    data, tasks = _run(count, fill * 150, fill * 150, 6, (0, count - 1))
    text = body(data, tasks, MOVED)
    _fits(text)
    _kept(text)
    assert text.count(flagging.HEADING) == 2
    assert "Left out to keep this under GitHub's size limit: " in text
    for line in text.splitlines():
        assert (len(line) - len(line.rstrip("\\"))) % 2 == 0


def test_passed_checks_go_first_then_goals_then_summaries() -> None:
    data, tasks = _run(24, "Add it. " * 20, "Do it. " * 20, 80)
    text = body(data, tasks, MOVED)
    _fits(text)
    left = _left_out(text)
    assert "passed checks" in left
    assert "goals" not in left
    assert text.count("Goal: ") == 24
    assert text.count("Add it") == 24 * 20

    data, tasks = _run(24, "Add it. " * 400, "Do it. " * 100, 5)
    text = body(data, tasks, MOVED)
    _fits(text)
    left = _left_out(text)
    assert "121 passed checks, 24 goals, " in left
    assert "summaries" in left
    assert "cost lines" not in left


def test_a_run_with_very_many_tasks_keeps_what_must_stay() -> None:
    data, tasks = _run(1500, PUNCTUATED * 20, PUNCTUATED * 20, 3, (0, 750, 1499))
    text = body(data, tasks, MOVED)
    _fits(text)
    _kept(text)
    assert text.count(flagging.HEADING) == 3
    for index in (0, 750, 1499):
        assert f"**task-{index}**" in text


def test_a_heading_stays_while_a_note_of_its_task_does() -> None:
    data, tasks = _run(400, PUNCTUATED * 30, PUNCTUATED * 30, 1, (5,))
    text = body(data, tasks, "")
    assert text.count("**task-5**") == 1
    assert text.index(flagging.HEADING) > text.index("**task-5**")


def test_a_body_cut_to_fit_is_accepted_by_github(github: FakeGitHub) -> None:
    data, tasks = _run(400, PUNCTUATED * 150, PUNCTUATED * 150, 6, (0,))
    text = body(data, tasks, MOVED)
    assert len(text) > 40_000
    GitHubApp(TOKEN, github.url).open("sean-reid/relay", "relay/run-01234567", "main", "t", text)
    assert github.pulls[0]["body"] == text

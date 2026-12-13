from pathlib import Path
from typing import Any

import pytest
from fake_github import TOKEN, FakeGitHub

from relay_domain.conventional import ChangeType
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest, Task, TaskKind
from relay_domain.tasks import REUSED_FROM
from relay_publish import flagging, pulltext
from relay_publish.github_app import GitHubApp
from relay_publish.pulltext import (
    body,
    rendered_description,
    rendered_title,
    text_problems,
    title,
)

RUN = "0123456789abcdef"
RUN_FILE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice" / "run.yaml"
HEAD = "d" * 40
MAX_BODY_BYTES = 60_000
SECRET = "ghp_0123456789abcdefghij0123456789abcdefgh"
MAX_GOAL = pulltext.MAX_GOAL
MAX_DETAIL = pulltext.MAX_DETAIL
GITHUB_LIMIT = 65_536
MOVED = "`main` has moved from `aaaaaaaaaaaa` to `bbbbbbbbbbbb` since this run started."
LAST = f"The full record is in `agentctl report {RUN}`.\n"
ALL_PASSED = "All checks passed on each task and on the combined result."


def _task(
    name: str,
    change: ChangeType = ChangeType.FEAT,
    goal: str = "Do the thing.",
    checks: tuple[str, ...] = ("unit",),
) -> Task:
    return Task(
        id=name,
        kind=TaskKind.CODE,
        change_type=change,
        environment="python@1",
        goal=goal,
        writable_paths=("src/**",),
        model_budget_usd="1.00",
        route_policy="standard-code@1",
        acceptance_checks=checks,
    )


def _manifest(*tasks: Task, **text: Any) -> RunManifest:
    base = RunManifest.model_validate(load_yaml(RUN_FILE.read_text()))
    return base.model_copy(update={"tasks": tuple(tasks), **text})


def _check(
    check_id: str = "unit", outcome: str = "passed", commit: str = "e" * 40
) -> dict[str, Any]:
    return {"check_id": check_id, "outcome": outcome, "commit": commit, "detail": ""}


def _data(*tasks: Task, summary: str = "Add it.") -> dict[str, Any]:
    entries = []
    for task in tasks:
        attempt = {
            "attempt_id": f"{task.id}-1",
            "result": {"summary": summary},
            "checks": [_check(name) for name in task.acceptance_checks],
            "evidence": {"model": "some-model", "ledger_usd": "0.0123"},
        }
        entries.append(
            {"id": task.id, "record": {"state": "accepted"}, "attempts": [attempt]},
        )
    names = list(dict.fromkeys(name for task in tasks for name in task.acceptance_checks))
    return {
        "run": {"run_id": RUN},
        "tasks": entries,
        "candidate": {
            "head": HEAD,
            "base_commit": "a" * 40,
            "integrated": [
                {
                    "task_id": task.id,
                    "attempt_id": f"{task.id}-1",
                    "candidate_commit": "e" * 40,
                    "head": HEAD,
                }
                for task in tasks
            ],
            "checks": [_check(name, commit=HEAD) for name in names],
        },
    }


def _attempt(data: dict[str, Any], index: int = 0) -> dict[str, Any]:
    attempt: dict[str, Any] = data["tasks"][index]["attempts"][0]
    return attempt


def _lose(data: dict[str, Any], name: str, state: str) -> None:
    """Leave `name` out of the combined result, as a task that did not finish would be."""
    data["candidate"]["integrated"] = [
        step for step in data["candidate"]["integrated"] if step["task_id"] != name
    ]
    entry = next(entry for entry in data["tasks"] if entry["id"] == name)
    entry["record"] = {"state": state}


TASKS = [_task("parser", goal="Parse the input."), _task("printer", goal="Print the tree.")]


def test_the_owners_title_and_description_make_the_whole_page() -> None:
    manifest = _manifest(
        *TASKS,
        pull_title="feat: prove Brooks' theorem",
        pull_description="Proves Brooks' theorem in Lean, through 23 supporting lemmas. "
        "No statement was changed.",
    )
    data = _data(*TASKS)
    assert title(data, manifest) == "feat: prove Brooks' theorem"
    assert body(data, manifest, "") == (
        "Proves Brooks' theorem in Lean, through 23 supporting lemmas. "
        "No statement was changed.\n\n"
        f"{ALL_PASSED}\n\n"
        f"The full record is in `agentctl report {RUN}`.\n"
    )


def test_a_run_of_24_tasks_with_the_owners_text_is_the_same_few_lines() -> None:
    tasks = [_task(f"lemma-{n}") for n in range(24)]
    manifest = _manifest(*tasks, pull_title="feat: prove Brooks' theorem", pull_description="Done.")
    text = body(_data(*tasks), manifest, "")
    assert text == f"Done.\n\n{ALL_PASSED}\n\n{LAST}"


def test_without_the_fields_the_body_names_each_task_in_one_line() -> None:
    manifest = _manifest(*TASKS)
    data = _data(*TASKS)
    assert title(data, manifest) == "feat: parser and printer"
    assert body(data, manifest, "") == (
        "The run has 2 tasks:\n"
        "- parser: Parse the input.\n"
        "- printer: Print the tree.\n\n"
        f"{ALL_PASSED}\n\n"
        f"{LAST}"
    )


def test_one_task_without_the_fields_says_the_task_passed() -> None:
    manifest = _manifest(TASKS[0])
    text = body(_data(TASKS[0]), manifest, "")
    assert text == (
        "The run has 1 task:\n- parser: Parse the input.\n\n"
        "All checks passed on the task and on the combined result.\n\n" + LAST
    )


def test_many_tasks_without_the_fields_are_counted_and_cut_after_ten() -> None:
    tasks = [_task(f"task-{n:02}", goal=f"Do part {n}.") for n in range(24)]
    manifest = _manifest(*tasks)
    data = _data(*tasks)
    assert title(data, manifest) == "feat: task-00, task-01, task-02 and 21 more"
    lines = body(data, manifest, "").splitlines()
    assert lines[0] == "The run has 24 tasks:"
    assert lines[1] == "- task-00: Do part 0."
    assert lines[10] == "- task-09: Do part 9."
    assert lines[11] == "- and 14 more"
    assert lines[12] == ""


def test_a_long_goal_is_cut_to_one_short_line() -> None:
    manifest = _manifest(_task("a", goal="word " * 200))
    line = body(_data(_task("a")), manifest, "").splitlines()[1]
    assert line.startswith("- a: word word")
    assert line.endswith("...")
    assert len(line) < 120


def test_one_task_takes_its_type_and_its_summary() -> None:
    task = _task("task-0", ChangeType.FIX)
    assert title(_data(task, summary="Handle empty input."), _manifest(task)) == (
        "fix: handle empty input"
    )


def test_a_long_summary_is_cut_to_72_characters() -> None:
    summary = "Rework the upload client so a slow connection retries with backoff and reports it"
    task = _task("task-0")
    found = title(_data(task, summary=summary), _manifest(task))
    assert len(found) <= 72
    assert found.startswith("feat: rework the upload client")


def test_several_tasks_with_mixed_types_are_a_feature() -> None:
    tasks = [_task("one", ChangeType.DOCS), _task("two", ChangeType.FIX)]
    assert title(_data(*tasks), _manifest(*tasks)) == "feat: one and two"


def test_several_tasks_with_one_type_use_it() -> None:
    tasks = [_task("one", ChangeType.DOCS), _task("two", ChangeType.DOCS), _task("three")]
    tasks[2] = tasks[2].model_copy(update={"change_type": ChangeType.DOCS})
    assert title(_data(*tasks), _manifest(*tasks)) == "docs: one, two and three"


def test_ids_too_long_to_name_fall_back_to_a_count() -> None:
    tasks = [_task("a" * 60), _task("b" * 60)]
    assert title(_data(*tasks), _manifest(*tasks)) == f"feat: 2 tasks from run {RUN[:8]}"


def test_a_refused_summary_falls_back_to_the_goal() -> None:
    task = _task("task-0", goal="Document the reach function.")
    data = _data(task, summary="Generated with a tool")
    assert title(data, _manifest(task)) == "feat: document the reach function"


def test_the_workers_subject_comes_before_its_summary() -> None:
    task = _task("task-0")
    data = _data(task, summary="Implemented Duration (add, neg, ordering) in the crate")
    _attempt(data)["result"]["subject"] = "add Duration and ISO parsing"
    assert title(data, _manifest(task)) == "feat: add Duration and ISO parsing"


def test_the_owners_non_default_type_leads_the_title() -> None:
    task = _task("task-0", ChangeType.REFACTOR)
    assert title(_data(task, summary="Split the parser."), _manifest(task)) == (
        "refactor: split the parser"
    )


def test_a_moved_base_comes_first() -> None:
    manifest = _manifest(*TASKS, pull_description="Done.")
    text = body(_data(*TASKS), manifest, MOVED)
    assert text.startswith(f"{MOVED}\n\nDone.\n\n")


def test_a_flagged_decision_comes_before_the_description() -> None:
    manifest = _manifest(*TASKS, pull_description="Done.")
    data = _data(*TASKS)
    _attempt(data, 1)["result"]["flagged"] = [
        {"summary": "Widen the scope", "rationale": "It reads better"}
    ]
    assert body(data, manifest, "") == (
        "On task printer, the worker flagged a decision: Widen the scope. "
        "Its reason: It reads better.\n\n"
        f"Done.\n\n{ALL_PASSED}\n\n{LAST}"
    )


def test_a_failed_task_is_named_and_the_owners_text_is_not_used() -> None:
    manifest = _manifest(
        *TASKS, pull_title="feat: parse and print", pull_description="Parses and prints."
    )
    data = _data(*TASKS)
    _lose(data, "printer", "failed")
    assert title(data, manifest) == "feat: add it"
    assert body(data, manifest, "") == (
        "Task printer failed, so it is not in this pull request.\n"
        "The title and description written before the run describe all of it, "
        "so they are not used here.\n\n"
        "This pull request holds 1 of the run's 2 tasks:\n"
        "- parser: Parse the input.\n\n"
        f"{LAST}"
    )


@pytest.mark.parametrize(
    ("state", "words"),
    [
        ("cancelled", "was cancelled"),
        ("blocked", "is blocked"),
        ("running", "is not finished"),
        ("accepted", "was accepted but its work did not reach the combined result"),
        (None, "was not run"),
    ],
)
def test_a_task_that_is_not_in_the_pull_request_says_why(state: str | None, words: str) -> None:
    manifest = _manifest(*TASKS)
    data = _data(*TASKS)
    _lose(data, "parser", state or "x")
    if state is None:
        data["tasks"][0]["record"] = None
    text = body(data, manifest, "")
    assert text.startswith(f"Task parser {words}, so it is not in this pull request.\n\n")
    assert "All checks passed" not in text


def test_a_task_the_run_never_listed_is_not_in_the_pull_request() -> None:
    manifest = _manifest(*TASKS)
    data = _data(*TASKS)
    _lose(data, "parser", "x")
    data["tasks"] = data["tasks"][1:]
    assert body(data, manifest, "").startswith(
        "Task parser was not run, so it is not in this pull request.\n"
    )


def test_a_check_that_was_not_run_on_a_task_is_said_and_all_passed_is_not() -> None:
    manifest = _manifest(*TASKS, pull_description="Done.")
    data = _data(*TASKS)
    _attempt(data)["checks"] = []
    text = body(data, manifest, "")
    assert text == f"Check unit was not run on task parser.\n\nDone.\n\n{LAST}"


def test_the_source_and_the_closed_issues_follow_the_description() -> None:
    manifest = _manifest(
        *TASKS, pull_description="Done.", work_source="octo-org/example#7", closes=(7, 9)
    )
    assert body(_data(*TASKS), manifest, "") == (
        "Done.\n\nSource: https://github.com/octo-org/example/issues/7\n\n"
        f"Closes #7\nCloses #9\n\n{ALL_PASSED}\n\n{LAST}"
    )


def test_a_paper_source_names_the_file_and_the_section() -> None:
    manifest = _manifest(*TASKS, pull_description="Done.", work_source="paper/main.tex#sec:intro")
    assert "\n\nSource: paper/main.tex, section sec:intro\n\n" in body(_data(*TASKS), manifest, "")


def test_no_issue_is_closed_by_a_pull_request_that_is_missing_a_task_or_failed_a_check() -> None:
    manifest = _manifest(*TASKS, pull_description="Done.", closes=(7,), work_source="o/r#7")
    lost = _data(*TASKS)
    _lose(lost, "printer", "failed")
    failing = _data(*TASKS)
    _attempt(failing)["checks"] = [_check("unit", "failed")]
    for data in (lost, failing):
        text = body(data, manifest, "")
        assert "Closes" not in text
        assert "Source: https://github.com/o/r/issues/7" in text


@pytest.mark.parametrize(
    ("outcome", "words"),
    [
        ("failed", "failed"),
        ("not_run", "was not run"),
        ("inconclusive", "gave no verdict"),
        ("environment_error", "could not run because of an environment error"),
    ],
)
def test_a_check_that_did_not_pass_is_named_with_what_happened(outcome: str, words: str) -> None:
    manifest = _manifest(*TASKS, pull_description="Done.")
    data = _data(*TASKS)
    data["candidate"]["checks"] = [_check("unit", outcome, HEAD) | {"detail": "boom (twice)"}]
    text = body(data, manifest, "")
    assert text == (
        f"Check unit {words} on the combined result. It said: boom (twice).\n\nDone.\n\n{LAST}"
    )


def test_combined_checks_that_took_a_tasks_pass_are_counted_and_said_so() -> None:
    manifest = _manifest(_task("parser", checks=("unit", "lint")))
    data = _data(_task("parser", checks=("unit", "lint")))
    note = f"{REUSED_FROM} parser-1: every input is unchanged"
    data["candidate"]["checks"][0]["detail"] = note
    text = body(data, manifest, "")
    assert (
        "All checks passed on the task and on the combined result.\n"
        "1 of the 2 combined checks was not run again, "
        "because its inputs had not changed since its task passed it.\n\n"
    ) in text
    data["candidate"]["checks"][1]["detail"] = note
    assert "2 of the 2 combined checks were not run again, because their inputs" in body(
        data, manifest, ""
    )
    data["candidate"]["checks"][1]["outcome"] = "failed"
    assert "not run again" not in body(data, manifest, "")


def test_a_check_recorded_on_another_commit_is_not_called_passed() -> None:
    manifest = _manifest(*TASKS)
    data = _data(*TASKS)
    _attempt(data)["checks"] = [_check(commit="f" * 40)]
    text = body(data, manifest, "")
    assert text.startswith(
        "Check unit passed on another commit than the one in this pull request, on task parser.\n\n"
    )
    assert "All checks passed" not in text


def test_a_combined_check_recorded_on_another_head_is_not_called_passed() -> None:
    manifest = _manifest(*TASKS)
    data = _data(*TASKS)
    data["candidate"]["checks"] = [_check(commit="f" * 40)]
    assert "on the combined result.\n\n" in body(data, manifest, "")
    assert "All checks passed" not in body(data, manifest, "")


def test_a_combined_check_the_run_names_but_did_not_record_was_not_run() -> None:
    manifest = _manifest(_task("parser", checks=("unit", "lint")))
    data = _data(_task("parser", checks=("unit", "lint")))
    data["candidate"]["checks"] = data["candidate"]["checks"][:1]
    assert body(data, manifest, "").startswith("Check lint was not run on the combined result.\n")


def test_a_run_with_no_candidate_says_the_result_was_not_checked() -> None:
    manifest = _manifest(*TASKS)
    data = _data(*TASKS)
    data["candidate"] = None
    text = body(data, manifest, "")
    assert text.startswith(
        "Task parser was accepted but its work did not reach the combined result, "
        "so it is not in this pull request.\n"
    )
    assert "\n\nThe combined result was not checked.\n\n" in text


def test_a_candidate_with_no_checks_has_none_to_call_passed() -> None:
    manifest = _manifest(*TASKS)
    data = _data(*TASKS)
    data["candidate"]["checks"] = []
    assert "All checks passed" not in body(data, manifest, "")


def test_a_check_with_two_records_counts_as_failed_if_any_did() -> None:
    manifest = _manifest(TASKS[0])
    data = _data(TASKS[0])
    _attempt(data)["checks"] = [_check(), _check(outcome="failed")]
    assert body(data, manifest, "").startswith("Check unit failed on task parser.\n")


def test_an_unknown_outcome_is_said_not_passed() -> None:
    manifest = _manifest(TASKS[0])
    data = _data(TASKS[0])
    data["candidate"]["checks"] = [_check(outcome="odd", commit=HEAD)]
    assert "Check unit ended as odd on the combined result.\n" in body(data, manifest, "")


def test_title_and_description_with_hostile_text_are_neutralised() -> None:
    hostile = (
        "Done </details> --> <!-- @someone fixed #12 and GH-7. "
        "ghp_0123456789abcdefghij0123456789abcdefgh https://u:pw@host/x?token=abc "
        "[x](http://e.invalid) :smile: \u6f22\u5b57 caf\u00e9 " + "w" * 400
    )
    manifest = _manifest(
        *TASKS,
        pull_title="feat: fix #12 for @someone with ghp_0123456789abcdefghij0123456789abcdefgh",
        pull_description=hostile[:500],
    )
    found = title(_data(*TASKS), manifest)
    assert found == "feat: fix 12 for someone with [redacted]"
    text = body(_data(*TASKS), manifest, "")
    paragraph = text.split("\n\n")[0]
    assert "\n" not in paragraph
    assert "\\</details> --> \\<!-- someone fixed 12 and 7." in paragraph
    assert "[redacted]" in paragraph
    assert "ghp_" not in text
    assert "pw@" not in text
    assert "token=abc" not in text
    assert "[x\\](http\\://e.invalid)" in paragraph
    assert "\u6f22\u5b57 caf\u00e9" in paragraph
    assert "@" not in paragraph


def test_a_title_holds_no_backslash_and_the_text_only_the_ones_markdown_needs() -> None:
    assert rendered_title("feat: add SpareColour.lean and a_b (c)") == (
        "feat: add SpareColour.lean and a_b (c)"
    )
    assert rendered_description("Adds SpareColour.lean and a_b (c).") == (
        "Adds SpareColour.lean and a_b (c)."
    )


def test_a_title_that_neutralising_would_break_is_not_used() -> None:
    assert rendered_title("feat: ghp_0123456789abcdefghij0123456789abcdefgh") == "feat: [redacted]"
    assert rendered_title("feat: x\ny") == "feat: x y"
    assert rendered_title("nonsense") is None
    assert rendered_title(None) is None
    assert rendered_description(None) is None
    assert rendered_description("...") is None


def test_a_credential_in_the_text_is_reported_by_field_and_by_its_first_four_characters() -> None:
    manifest = _manifest(
        *TASKS,
        pull_title=f"feat: use {SECRET}",
        pull_description="Bearer abcdef0123456789 works.",
    )
    assert text_problems(manifest) == [
        'pull_title looks like it holds a credential (it starts with "ghp_")',
        'pull_description looks like it holds a credential (it starts with "Bear")',
    ]
    assert text_problems(_manifest(*TASKS, pull_title="feat: fine")) == []


@pytest.mark.parametrize(
    "text",
    [
        "feat: add bearer auth",
        "Adds bearer auth.",
        "Sends a bearer token with each request.",
        "The bearer of the key is the caller.",
    ],
)
def test_bearer_as_a_word_in_the_owners_text_is_not_a_credential(text: str) -> None:
    manifest = _manifest(*TASKS, pull_title="feat: add bearer auth", pull_description=text)
    assert text_problems(manifest) == []
    assert rendered_description(text) == text
    assert rendered_title("feat: add bearer auth") == "feat: add bearer auth"


@pytest.mark.parametrize(
    "text",
    ["Bearer abc.def", "bearer abc123", "Bearer " + "a" * 16, "Authorization: Bearer x1y2z3"],
)
def test_bearer_followed_by_something_token_like_is_a_credential(text: str) -> None:
    assert text_problems(_manifest(*TASKS, pull_description=text))
    assert "[redacted]" in (rendered_description(text) or "")


def test_worker_text_keeps_the_strict_bearer_rule() -> None:
    assert flagging.screened("sends bearer auth") == "sends [redacted]"
    assert flagging.screened("sends bearer auth", owner=True) == "sends bearer auth"


def _across(width: int, pad: str = "a ") -> str:
    """Text whose credential starts a few characters before the cut at `width`."""
    return (pad * width)[: width - 10] + SECRET


def test_a_credential_in_worker_text_never_reaches_the_body_even_when_a_limit_cuts_it() -> None:
    manifest = _manifest(*TASKS)
    for lead in (_across(flagging.MAX_FLAG_CHARS), "", "short "):
        data = _data(*TASKS)
        _attempt(data)["result"]["flagged"] = [
            {"summary": lead + SECRET, "rationale": lead + SECRET}
        ]
        text = body(data, manifest, "")
        assert "ghp" not in text
        assert "[redacted]" in text


def test_a_credential_in_a_check_detail_never_reaches_the_body_even_when_the_limit_cuts_it() -> (
    None
):
    manifest = _manifest(*TASKS)
    for detail in (SECRET, _across(MAX_DETAIL)):
        data = _data(*TASKS)
        data["candidate"]["checks"] = [_check("unit", "failed", HEAD) | {"detail": detail}]
        text = body(data, manifest, "")
        assert "ghp" not in text
        assert "[redacted]" in text


def test_a_credential_in_a_worker_title_or_a_goal_never_reaches_the_page() -> None:
    task = _task("task-0", goal=_across(MAX_GOAL))
    for field in ("subject", "summary"):
        data = _data(task)
        _attempt(data)["result"] |= {field: f"add {SECRET}"}
        manifest = _manifest(task)
        page = title(data, manifest) + body(data, manifest, "")
        assert "ghp" not in page
    plain = _task("task-0", goal=f"Use {SECRET} now")
    data = _data(plain, summary=".")
    manifest = _manifest(plain)
    assert title(data, manifest) == "feat: use [redacted] now"
    assert "ghp" not in body(data, manifest, "")
    long = _manifest(_task("task-0", goal=_across(MAX_GOAL)))
    assert "ghp" not in body(_data(_task("task-0")), long, "")


def _many(count: int, flagged: bool = True) -> tuple[dict[str, Any], RunManifest]:
    tasks = [_task(f"task-{n}", goal="Do it. " * 40, checks=("unit", "lint")) for n in range(count)]
    data = _data(*tasks, summary="Add it. " * 40)
    for index in range(count):
        attempt = _attempt(data, index)
        attempt["checks"] = [_check("unit", "failed") | {"detail": "(x) " * 100}, _check("lint")]
        if flagged:
            attempt["result"]["flagged"] = [
                {"summary": "(a) [b] *c* _d_ `e` $f " * 20, "rationale": "<g> &h; " * 40}
            ] * 3
    return data, _manifest(*tasks)


@pytest.mark.parametrize("count", [3, 24, 1500])
def test_a_body_with_very_many_flagged_decisions_and_failed_checks_stays_under_the_limit(
    count: int,
) -> None:
    data, manifest = _many(count)
    text = body(data, manifest, MOVED)
    assert len(text.encode()) <= MAX_BODY_BYTES
    assert len(text.encode("utf-16-le")) // 2 <= GITHUB_LIMIT
    assert text.startswith(MOVED)
    assert text.endswith(LAST)
    listed = min(count * 3, flagging.MAX_LISTED)
    assert text.count("flagged a decision") == listed
    assert ("more flagged decisions are in the full record." in text) == (count * 3 > listed)
    assert ("more checks are in the full record." in text) == (count > flagging.MAX_LISTED)


def test_many_tasks_that_are_not_in_the_pull_request_are_counted() -> None:
    data, manifest = _many(60, flagged=False)
    for index in range(60):
        _lose(data, f"task-{index}", "failed")
    text = body(data, manifest, "")
    assert text.count("so it is not in this pull request") == flagging.MAX_LISTED
    assert "50 more tasks are in the full record." in text
    assert len(text.encode()) <= MAX_BODY_BYTES


def test_a_page_with_the_worst_escaping_is_accepted_by_github(github: FakeGitHub) -> None:
    data, manifest = _many(1500)
    manifest = manifest.model_copy(update={"pull_description": "(a) [b] *c* _d_ `e` $f " * 22})
    text = body(data, manifest, MOVED)
    GitHubApp(TOKEN, github.url).open("sean-reid/relay", "relay/run-01234567", "main", "t", text)
    assert github.pulls[0]["body"] == text


def _worst(fill: str, missing: bool) -> tuple[dict[str, Any], RunManifest]:
    """Every cap reached at once, with `fill` in every worker and owner string."""
    tasks = [
        _task(f"{'t' * 55}-{n:04}", goal=fill * 200, checks=("unit", "lint")) for n in range(60)
    ]
    data = _data(*tasks, summary=fill * 50)
    for index, task in enumerate(tasks):
        if missing and index % 2:
            _lose(data, task.id, "failed")
            continue
        attempt = _attempt(data, index)
        attempt["checks"] = [
            _check("unit", "failed") | {"detail": fill * 300},
            _check("lint", "environment_error") | {"detail": fill * 300},
        ]
        attempt["result"]["flagged"] = [
            {"summary": fill * 400, "rationale": fill * 400},
            {"summary": fill * 400, "rationale": fill * 400},
        ]
    manifest = _manifest(*tasks, pull_title="feat: " + "a" * 60, pull_description=fill * 500)
    return data, manifest


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("fill", ["\U0001d538", "*", "\\", "<_", "\U0001d538*"])
def test_the_worst_body_with_four_byte_and_escaped_characters_stays_under_the_limit(
    fill: str, missing: bool
) -> None:
    data, manifest = _worst(fill, missing)
    text = body(data, manifest, MOVED)
    assert len(text.encode()) < MAX_BODY_BYTES
    assert len(text.encode("utf-16-le")) // 2 <= GITHUB_LIMIT
    assert text.startswith(MOVED)
    assert text.endswith(LAST)

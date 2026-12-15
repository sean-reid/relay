"""A handoff with and without a pull request title and description, from init to the pull request.

Each test writes a spec, runs `initialize`, `prepare`, `agentctl review` and `submit` against a
local store, carries the run with a scripted worker, and publishes it as the App to the fake
GitHub, so the title and body asserted are what GitHub received.
"""

from pathlib import Path

import pytest
import yaml
from fake_github import FakeGitHub
from pull_support import deliver, handoff, publish
from pull_support import github as github
from slice_support import altered, write

from relay_cli.prepare import prepare
from relay_domain.conventional import MAX_SUBJECT
from relay_domain.proof import SCOPING_FILE
from relay_domain.results import ProposedDecision

TITLE = "feat: add reach to the notes and the command line"
DESCRIPTION = (
    "Adds the reach function to the API notes and a command-line entry for it. "
    "No existing text was changed."
)
SCOPE = ProposedDecision(
    summary="Also rewrite the notes format",
    rationale="The reach lines read better as a table",
    changes_scope=True,
    changes_theorem_meaning=False,
    changes_budget=False,
)
FALLBACK_BODY = (
    "The run has 2 tasks:\n"
    "- api: Add the reach function to the API notes.\n"
    "- cli: Add the command-line entry notes.\n\n"
    "All checks passed on each task and on the combined result.\n\n"
)


def _pull_request_section(screen: str) -> list[str]:
    lines = screen.splitlines()
    start = lines.index("PULL REQUEST")
    end = lines.index("WHAT AND WHERE")
    return lines[start + 1 : end - 1]


def test_the_owners_title_and_description_reach_the_pull_request_as_approved(
    tmp_path: Path, github: FakeGitHub
) -> None:
    done = deliver(tmp_path, pull_title=TITLE, pull_description=DESCRIPTION)
    assert _pull_request_section(done.review) == [
        f"  title: {TITLE}",
        "  description: Adds the reach function to the API notes and a command-line entry for it. "
        "No existing",
        "    text was changed.",
    ]
    assert done.review.index("PULL REQUEST") < done.review.index("WHAT AND WHERE")
    pull = publish(tmp_path, github, done)
    assert pull["title"] == TITLE
    assert pull["body"] == (
        f"{DESCRIPTION}\n\n"
        "All checks passed on each task and on the combined result.\n\n"
        f"The full record is in `agentctl report {done.run_id}`.\n"
    )


def test_without_the_fields_the_pull_request_names_its_tasks_and_the_screen_says_so(
    tmp_path: Path, github: FakeGitHub
) -> None:
    done = deliver(tmp_path)
    assert "pull_title" not in done.run_yaml
    assert "pull_description" not in done.run_yaml
    assert _pull_request_section(done.review) == [
        "  no title or description was written; the pull request names the tasks instead"
    ]
    pull = publish(tmp_path, github, done)
    assert pull["title"] == "feat: api and cli"
    assert (
        pull["body"] == FALLBACK_BODY + f"The full record is in `agentctl report {done.run_id}`.\n"
    )


def test_a_title_without_a_description_keeps_the_fallback_text(
    tmp_path: Path, github: FakeGitHub
) -> None:
    done = deliver(tmp_path, pull_title=TITLE)
    assert _pull_request_section(done.review) == [
        f"  title: {TITLE}",
        "  description: none written; the pull request names the tasks instead",
    ]
    pull = publish(tmp_path, github, done)
    assert pull["title"] == TITLE
    assert (
        pull["body"] == FALLBACK_BODY + f"The full record is in `agentctl report {done.run_id}`.\n"
    )


def test_a_flagged_decision_comes_before_the_owners_description(
    tmp_path: Path, github: FakeGitHub
) -> None:
    step = write(
        "src/api.txt", "reach and more\n", summary="describe reach", proposed_decisions=(SCOPE,)
    )
    done = deliver(tmp_path, altered(api=(step,)), pull_title=TITLE, pull_description=DESCRIPTION)
    pull = publish(tmp_path, github, done)
    assert pull["title"] == TITLE
    assert pull["body"] == (
        "On task api, the worker flagged a decision: Also rewrite the notes format. "
        "Its reason: The reach lines read better as a table.\n\n"
        f"{DESCRIPTION}\n\n"
        "All checks passed on each task and on the combined result.\n\n"
        f"The full record is in `agentctl report {done.run_id}`.\n"
    )


def test_hostile_text_that_init_accepts_is_neutralised_in_the_pull_request(
    tmp_path: Path, github: FakeGitHub
) -> None:
    long_word = "x" * 300
    done = deliver(
        tmp_path,
        pull_title="feat: fix #12 for @someone",
        pull_description=(
            "Done </details> --> <!-- @someone #12 [a](http://e.invalid)\n\n"
            "# not a heading\n- not a list\n"
            f"caf\u00e9 \u6f22\u5b57 {long_word}"
        ),
    )
    assert "pull_description:" in done.run_yaml
    screen = "\n".join(_pull_request_section(done.review))
    assert "title: feat: fix 12 for someone" in screen
    pull = publish(tmp_path, github, done)
    assert pull["title"] == "feat: fix 12 for someone"
    first = pull["body"].split("\n\n")[0]
    assert first == (
        "Done \\</details> --> \\<!-- someone 12 [a\\](http\\://e.invalid) "
        f"# not a heading - not a list caf\u00e9 \u6f22\u5b57 {long_word}"
    )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"pull_title": "feat: one\ntwo"}, "pull_title is more than one line"),
        ({"pull_title": "add reach"}, "pull_title is not a Conventional Commit subject"),
        ({"pull_title": "feat: " + "a" * MAX_SUBJECT}, "pull_title is 78 characters"),
        ({"pull_description": "a" * 501}, "pull_description is 501 characters"),
        ({"pull_description": "..."}, "pull_description has no words"),
        (
            {"pull_title": "feat: use ghp_0123456789abcdefghij0123456789abcdefgh"},
            "pull_title looks like it holds a credential",
        ),
        (
            {"pull_description": "The key is AKIAIOSFODNN7EXAMPLE."},
            "pull_description looks like it holds a credential",
        ),
    ],
)
def test_init_refuses_text_it_cannot_use_and_names_the_field(
    tmp_path: Path, fields: dict[str, str], message: str
) -> None:
    _, out, problems = handoff(tmp_path, **fields)
    assert any(message in problem for problem in problems), problems
    assert not out.exists()


def test_folded_yaml_text_is_stripped_and_written_strictly(tmp_path: Path) -> None:
    raw = (
        "pull_title: >\n  feat: add reach\n  to the notes\n"
        "pull_description: >\n  " + "word " * 99 + "\n  tail\n\n"
    )
    _, out, problems = handoff(tmp_path, raw)
    assert not problems, problems
    written = yaml.safe_load((out / "run.yaml").read_text())
    assert written["pull_title"] == "feat: add reach to the notes"
    assert written["pull_description"] == "word " * 99 + "tail"
    assert len(written["pull_description"]) == 499


def test_a_description_is_measured_after_its_whitespace_is_collapsed(tmp_path: Path) -> None:
    spaced = ("a" * 40 + "\n\n   ") * 12 + "end"
    assert len(spaced) > 500
    _, out, problems = handoff(tmp_path / "a", pull_description=spaced)
    assert not problems, problems
    assert len(yaml.safe_load((out / "run.yaml").read_text())["pull_description"]) < 500
    _, _, problems = handoff(tmp_path / "b", pull_description="a " * 251)
    assert any("pull_description is 501 characters" in p for p in problems), problems


def test_run_yaml_keeps_the_strict_rules(tmp_path: Path) -> None:
    project, out, problems = handoff(tmp_path, pull_title=TITLE)
    assert not problems
    path = out / "run.yaml"
    path.write_text(path.read_text().replace(TITLE, TITLE + " "))
    refused = prepare(out, project)
    assert any("pull_title has a leading or trailing space" in p for p in refused.problems)


def test_prepare_refuses_a_manifest_edited_to_hold_text_it_cannot_use(tmp_path: Path) -> None:
    project, out, problems = handoff(tmp_path, pull_title=TITLE)
    assert not problems
    path = out / "run.yaml"
    path.write_text(path.read_text().replace(TITLE, "add reach"))
    refused = prepare(out, project)
    assert not refused.ready
    assert any("pull_title is not a Conventional Commit subject" in p for p in refused.problems)
    path.write_text(path.read_text().replace("add reach", "feat: use Bearer abcdef0123456789"))
    refused = prepare(out, project)
    assert 'pull_title looks like it holds a credential (it starts with "Bear")' in refused.problems


def test_the_fields_are_the_only_difference_in_the_run_file(tmp_path: Path) -> None:
    _, plain, problems = handoff(tmp_path / "plain")
    assert not problems
    _, set_up, problems = handoff(tmp_path / "set", pull_title=TITLE, pull_description=DESCRIPTION)
    assert not problems
    before = yaml.safe_load((plain / "run.yaml").read_text())
    after = yaml.safe_load((set_up / "run.yaml").read_text())
    assert after.pop("pull_title") == TITLE
    assert after.pop("pull_description") == DESCRIPTION
    assert after == before
    assert not (plain / SCOPING_FILE).exists()

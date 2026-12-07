"""The sentences that mark a pull request left on a run that ended, shared with the dashboard."""

import json
from pathlib import Path

from relay_domain.publishing import LATE_PREFIXES, is_late_problem, late_problem, unchecked_problem

FIXTURE = Path(__file__).parents[3] / "fixtures" / "late-problems.json"
URL = "https://github.com/OWNER/REPO/pull/7"


def problems() -> list[str]:
    return [
        late_problem(URL, "the run was cancelled"),
        late_problem(URL, "the owner asked to cancel the run"),
        late_problem(URL, "the run was cancelled", merged=True),
        unchecked_problem("relay/run-0194f5a0"),
    ]


def test_the_fixture_the_dashboard_reads_holds_what_this_package_writes() -> None:
    written = {"prefixes": list(LATE_PREFIXES), "problems": problems()}
    assert json.loads(FIXTURE.read_text("utf-8")) == written


def test_each_sentence_is_recognised_and_an_ordinary_problem_is_not() -> None:
    assert all(is_late_problem(problem) for problem in problems())
    assert not is_late_problem("The branch is taken.")
    assert not is_late_problem(None)

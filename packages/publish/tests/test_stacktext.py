import itertools
from datetime import UTC, datetime
from typing import Any

import pytest

from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.conventional import MAX_SUBJECT, ChangeType
from relay_domain.milestones import MAX_MILESTONES, MAX_TITLE
from relay_domain.stacking import MilestoneRecord, MilestoneState
from relay_domain.tasks import CheckRecord
from relay_publish import stacktext
from relay_publish.stacktext import LandingText, MilestoneText

AT = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
RUN_ID = "abcd1234-0001"
COMMIT = "3" * 40
GITHUB_LIMIT = 65536
S = MilestoneState


def record(name: str, state: MilestoneState) -> MilestoneRecord:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": RUN_ID,
        "milestone_id": name,
        "state": state,
        "version": 0,
        "updated_at": AT,
    }
    passed = CheckRecord(
        check_id="tests",
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.FAILED if state is S.FAILED else CheckOutcome.PASSED,
        commit=COMMIT,
        detail="SECRET-CHECK-OUTPUT",
    )
    if state is not S.PENDING:
        data |= {"head": "1" * 40, "base": "2" * 40, "merged_head": COMMIT}
    if state in (S.CHECKED, S.PUBLISHED, S.MERGED, S.FAILED):
        data["checks"] = (passed,)
    if state in (S.PUBLISHED, S.MERGED):
        pull = {"number": 7, "url": f"https://github.com/sean-reid/relay/pull/{name.count('m')}"}
        data |= {"branch": f"relay/run-abcd1234/m/{name}", "pull_request": pull}
    if state is S.MERGED:
        data["merged_at"] = AT
    if state is S.FAILED:
        data["problem"] = "SECRET-PROBLEM-TEXT"
    return MilestoneRecord.model_validate(data)


def text(*names: str, title: str = "") -> LandingText:
    return LandingText(
        "add the parser and the printer",
        tuple(MilestoneText(name, title or f"Add {name}") for name in names),
    )


MIXES = list(itertools.product(list(S), repeat=2))


@pytest.mark.parametrize(("first", "second"), MIXES)
def test_a_body_names_each_milestone_with_its_state_and_stays_stable(
    first: MilestoneState, second: MilestoneState
) -> None:
    records = [record("m1", first), record("m2", second)]
    body = stacktext.index_body(RUN_ID, text("m1", "m2"), records)
    assert body == stacktext.index_body(RUN_ID, text("m1", "m2"), list(records))
    lines = [line for line in body.splitlines() if line.startswith("- ")]
    assert [line.split(": ")[0] for line in lines] == ["- `m1`", "- `m2`"]
    for line, state in zip(lines, (first, second), strict=True):
        assert f", {stacktext.STATE_WORDS[state.value]}" in line
    assert "SECRET" not in body
    assert body.count("merge commit") == 1


def test_a_published_or_merged_milestone_links_its_pull_request() -> None:
    body = stacktext.index_body(
        RUN_ID, text("m1", "m2"), [record("m1", S.MERGED), record("m2", S.PUBLISHED)]
    )
    assert "- `m1`: Add m1, merged, https://github.com/sean-reid/relay/pull/1" in body
    assert "- `m2`: Add m2, open, https://github.com/sean-reid/relay/pull/1" in body


def test_a_failed_milestone_says_to_see_the_run_and_nothing_more() -> None:
    body = stacktext.index_body(RUN_ID, text("m1"), [record("m1", S.FAILED)])
    assert "- `m1`: Add m1, failed, see the run\n" in body


def test_a_milestone_with_no_record_reads_as_waiting() -> None:
    assert "- `m1`: Add m1, waiting\n" in stacktext.index_body(RUN_ID, text("m1"), [])


def test_an_empty_milestone_says_so() -> None:
    records = [record("m1", S.MERGED), record("m2", S.CHECKED)]
    body = stacktext.index_body(RUN_ID, text("m1", "m2"), records, frozenset({"m2"}))
    assert "- `m2`: Add m2, adds nothing, already in the branch\n" in body


def test_bodies_match_across_line_endings_and_trailing_whitespace() -> None:
    body = stacktext.index_body(RUN_ID, text("m1"), [record("m1", S.CHECKED)])
    assert stacktext.same_body(body.rstrip().replace("\n", "\r\n"), body)
    assert stacktext.same_body(body.replace("waiting", "waiting  ").replace("next", "next "), body)
    assert not stacktext.same_body(body.replace("next", "merged"), body)


def test_ignored_milestones_are_left_out_of_the_comparison() -> None:
    both = text("m1", "m2")
    records = [record("m1", S.CHECKED), record("m2", S.CHECKED)]
    plain = stacktext.index_body(RUN_ID, both, records)
    marked = stacktext.index_body(RUN_ID, both, records, frozenset({"m2"}))
    assert not stacktext.same_body(plain, marked)
    assert stacktext.same_body(plain, marked, ["m2"])
    assert not stacktext.same_body(plain, marked, ["m1"])


def test_a_follow_up_names_the_index_it_follows() -> None:
    body = stacktext.index_body(
        RUN_ID, text("m1"), [record("m1", S.MERGED)], earlier="https://github.com/x/y/pull/9"
    )
    assert "The index pull request https://github.com/x/y/pull/9 was closed" in body


def test_a_title_cannot_make_a_link_or_a_mention() -> None:
    names = text("m1", title="Fix #12 for @someone")
    body = stacktext.index_body(RUN_ID, names, [record("m1", S.CHECKED)])
    assert "- `m1`: Fix 12 for someone, next" in body
    assert "#" not in body
    assert "@" not in stacktext.milestone_body(RUN_ID, names.milestones[0])


def test_a_body_has_no_heading_and_says_the_order_once() -> None:
    body = stacktext.index_body(RUN_ID, text("m1", "m2"), [record("m1", S.MERGED)])
    assert body == (
        "add the parser and the printer.\n\n"
        "This run lands in 2 steps, one pull request per milestone into "
        "`relay/run-abcd1234/integration`. Merge this pull request with a merge commit, "
        "not a squash or a rebase, so each milestone stays its own commit.\n\n"
        "The steps, in the order they land:\n\n"
        "- `m1`: Add m1, merged, https://github.com/sean-reid/relay/pull/1\n"
        "- `m2`: Add m2, waiting\n"
    )


def test_the_owners_title_and_description_name_the_index_pull_request() -> None:
    names = LandingText(
        "add the parser and the printer",
        text("m1").milestones,
        "feat: parse and print",
        "Parses the input and prints the tree.",
    )
    assert stacktext.index_title(RUN_ID, names) == "feat: parse and print"
    body = stacktext.index_body(RUN_ID, names, [])
    assert body.startswith("Parses the input and prints the tree.\n\nThis run lands in 1 step,")
    assert "add the parser" not in body


def test_an_owner_title_that_is_not_usable_leaves_the_summary_title() -> None:
    names = LandingText("add the parser", text("m1").milestones, "not a subject")
    assert stacktext.index_title(RUN_ID, names) == "feat: add the parser"


def test_the_index_text_with_hostile_owner_text_is_neutralised() -> None:
    names = LandingText(
        "add it",
        text("m1").milestones,
        "feat: fix #12 for @someone",
        "Done </details> <!-- @someone #12 ghp_0123456789abcdefghij0123456789abcdefgh",
    )
    assert stacktext.index_title(RUN_ID, names) == "feat: fix 12 for someone"
    first = stacktext.index_body(RUN_ID, names, []).splitlines()[0]
    assert first == "Done \\</details> \\<!-- someone 12 [redacted]"


@pytest.mark.parametrize("count", [30, MAX_MILESTONES])
def test_the_body_of_a_long_run_fits_what_github_accepts(count: int) -> None:
    names = tuple(f"milestone-{n}" for n in range(count))
    title = "".join("*_[]" if n % 2 else "x" for n in range(MAX_TITLE))
    body = stacktext.index_body(
        RUN_ID,
        text(*names, title=title),
        [record(name, S.PUBLISHED) for name in names],
    )
    assert len(body) < GITHUB_LIMIT


def test_the_titles_are_conventional_subjects_within_the_limit() -> None:
    milestone = MilestoneText("m1", "Add the parser, and a very long tail " * 5, ChangeType.FIX)
    title = stacktext.milestone_title(milestone)
    assert title.startswith("fix: add the parser")
    assert len(title) <= MAX_SUBJECT
    assert stacktext.milestone_title(MilestoneText("m2", "!!!")) == "feat: milestone m2"
    run = stacktext.index_title(RUN_ID, text("m1", "m2"))
    assert run == "feat: add the parser and the printer"
    blank = LandingText("...", text("m1").milestones)
    assert stacktext.index_title(RUN_ID, blank) == "feat: 1 milestone from run abcd1234"


def test_a_milestone_body_says_where_it_merges_and_who_merges_it() -> None:
    body = stacktext.milestone_body(RUN_ID, MilestoneText("m1", "Add m1"))
    assert "`relay/run-abcd1234/integration`" in body
    assert "pushing the merged commit, so nobody merges it here" in body
    assert "Milestone `m1` of run `abcd1234`: Add m1." in body

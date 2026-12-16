"""Which proposed mutations are kept and which are dropped, and under what reason."""

import json

import pytest

from relay_controller.mutate_validate import Proposal, Validated, parse, validate

BRIEF = "Clamp a value between two bounds.\nThe result never exceeds   the upper bound."
FILES = {
    "src/clamp.py": "def clamp(v, lo, hi):\n    return max(lo, min(v, hi))\n",
    "src/twice.py": "x = 1\nx = 1\n",
}


def item(**changes: object) -> dict[str, object]:
    return {
        "file": "src/clamp.py",
        "old": "min(v, hi)",
        "new": "min(v, hi + 1)",
        "rule": "The result never exceeds the upper bound.",
    } | changes


def check(*items: object) -> tuple[list[Proposal], dict[str, int]]:
    found = validate(
        items,
        FILES.get,
        lambda path: path.startswith("src/"),
        [BRIEF],
    )
    return found.kept, found.dropped


def test_a_proposal_that_meets_every_rule_is_kept_whatever_its_whitespace() -> None:
    kept, dropped = check(item())
    assert dropped == {}
    assert kept == [
        Proposal(
            "src/clamp.py",
            "min(v, hi)",
            "min(v, hi + 1)",
            "The result never exceeds the upper bound.",
        )
    ]


@pytest.mark.parametrize(
    ("proposal", "reason"),
    [
        (item(file="tests/exact.py"), "out_of_scope"),
        (item(file="src/missing.py"), "out_of_scope"),
        (item(old="min(v, nothing)"), "not_found"),
        (item(file="src/twice.py", old="x = 1", new="x = 2"), "ambiguous"),
        (item(new="min(v, hi)"), "unchanged"),
        (item(rule="The result is always an integer."), "unquoted"),
        (item(rule="the Upper Bound is exceeded"), "unquoted"),
        (item(rule=""), "malformed"),
        (item(old=""), "malformed"),
        (item(new=3), "malformed"),
        ("not an object", "malformed"),
    ],
)
def test_each_way_to_be_dropped_lands_in_its_own_count(proposal: object, reason: str) -> None:
    kept, dropped = check(proposal)
    assert kept == []
    assert dropped == {reason: 1}


def test_a_proposal_made_twice_is_kept_once() -> None:
    kept, dropped = check(item(), item())
    assert len(kept) == 1
    assert dropped == {"repeated": 1}


def test_a_reply_may_be_fenced_or_wrapped_in_an_object() -> None:
    listed = json.dumps([item()])
    assert parse(listed) == [item()]
    assert parse(f"```json\n{listed}\n```") == [item()]
    assert parse(json.dumps({"mutations": [item()]})) == [item()]
    assert parse("Here are some edits.") is None
    assert parse(json.dumps({"other": []})) is None


RUST_SOURCE = """\
/// Returns the leftmost-first match of this regex in the haystack given, or
/// `None` if no match exists.
///
/// The search uses the \u201cleftmost-first\u201d semantics, which is
/// the same as Perl-like regex engines \u2014 the first alternation that
/// matches wins.
//! This crate compiles a pattern once and then
//! reuses the program for every search.
# A comment in a script wraps over
# two lines.
/*
 * The cache must not be shared
 * between threads.
 */
"""


def rust(rule: str) -> Validated:
    return validate(
        [item(rule=rule)],
        FILES.get,
        lambda path: path.startswith("src/"),
        [RUST_SOURCE],
    )


@pytest.mark.parametrize(
    "rule",
    [
        "Returns the leftmost-first match of this regex in the haystack given, or `None` if no "
        "match exists.",
        "Returns the leftmost-first match of this regex in the haystack given, or\n"
        "/// `None` if no match exists.",
        "Returns the leftmost-first match of this regex in the haystack given, or "
        "/// `None` if no match exists.",
        'The search uses the "leftmost-first" semantics, which is the same as Perl-like regex '
        "engines - the first alternation that matches wins.",
        "This crate compiles a pattern once and then reuses the program for every search.",
        "A comment in a script wraps over two lines.",
        "The cache must not be shared between threads.",
    ],
)
def test_a_quote_that_differs_from_wrapped_comment_text_only_in_markers_quotes_and_dashes_is_kept(
    rule: str,
) -> None:
    found = rust(rule)
    assert found.dropped == {}
    assert len(found.kept) == 1
    assert found.unquoted == []


@pytest.mark.parametrize(
    "rule",
    [
        "Returns the leftmost-first match of this regex in the haystack, or `None` if no match "
        "exists.",
        "Returns the rightmost-first match of this regex in the haystack given, or `None` if no "
        "match exists.",
        "The search always returns every match of the pattern in the haystack.",
        "the same as Perl-like regex engines the first alternation that wins",
        "The cache must not be shared between threads. It is thread safe.",
    ],
)
def test_a_shortened_reworded_invented_or_extended_quote_is_refused_and_kept_for_a_later_look(
    rule: str,
) -> None:
    found = rust(rule)
    assert found.kept == []
    assert found.dropped == {"unquoted": 1}
    assert found.unquoted == [rule]


def test_the_quotes_kept_from_refused_proposals_are_capped() -> None:
    refused = [item(rule=f"A rule number {number} the brief never states.") for number in range(30)]
    found = validate(refused, FILES.get, lambda path: True, [BRIEF])
    assert found.dropped == {"unquoted": 30}
    assert len(found.unquoted) == 20


def test_a_marker_only_in_the_quote_is_ignored_because_both_sides_are_normalised() -> None:
    found = rust(
        "Returns the leftmost-first match of this regex in the haystack given, or // "
        "`None` if no match exists."
    )
    assert len(found.kept) == 1
    assert found.unquoted == []

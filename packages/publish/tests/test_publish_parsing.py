import json
from pathlib import Path

import pytest

from relay_publish.publish import Found, PublishError, PullState, located, parse_pulls, ranked

A = "a" * 40
B = "b" * 40


def _listing(*items: tuple[str, str, str]) -> str:
    return json.dumps(
        [{"url": url, "state": state, "headRefOid": oid} for url, state, oid in items]
    )


def test_an_empty_listing_has_no_pull_requests() -> None:
    assert parse_pulls("[]") == ()


def test_states_print_in_upper_case_and_come_back_ranked() -> None:
    listing = _listing(
        ("https://github.test/o/r/pull/1", "CLOSED", A),
        ("https://github.test/o/r/pull/2", "MERGED", B),
        ("https://github.test/o/r/pull/3", "OPEN", A),
        ("https://github.test/o/r/pull/4", "CLOSED", B),
    )
    assert parse_pulls(listing) == (
        Found("https://github.test/o/r/pull/3", PullState.OPEN, A),
        Found("https://github.test/o/r/pull/2", PullState.MERGED, B),
        Found("https://github.test/o/r/pull/1", PullState.CLOSED, A),
        Found("https://github.test/o/r/pull/4", PullState.CLOSED, B),
    )


def test_ranking_does_not_depend_on_the_order_given() -> None:
    pulls = [Found(f"u{i}", state, A) for i, state in enumerate(PullState)]
    assert ranked(reversed(pulls)) == ranked(pulls)
    assert [pull.state for pull in ranked(pulls)] == [
        PullState.OPEN,
        PullState.MERGED,
        PullState.CLOSED,
    ]


@pytest.mark.parametrize(
    "listing",
    ["not json", "{}", '[{"url": "u"}]', _listing(("u", "DRAFT", A))],
)
def test_a_listing_that_is_not_what_gh_prints_is_refused(listing: str) -> None:
    with pytest.raises(PublishError, match="unexpected"):
        parse_pulls(listing)


def test_a_remote_naming_a_path_is_made_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert located("./here.git") == str(tmp_path.resolve() / "here.git")
    assert located("nested/dir.git") == str(tmp_path.resolve() / "nested" / "dir.git")
    assert located("../up.git") == str(tmp_path.resolve().parent / "up.git")
    assert located("~/mine.git") == str((tmp_path / "home").resolve() / "mine.git")
    assert located(".hidden") == str(tmp_path.resolve() / ".hidden")


@pytest.mark.parametrize(
    "remote",
    [
        "origin",
        "git@github.com:owner/repo.git",
        "github.com:owner/repo.git",
        "https://github.com/owner/repo.git",
        "ssh://git@github.com/owner/repo.git",
        "file:///tmp/repo.git",
    ],
)
def test_a_remote_that_is_not_a_path_is_left_alone(remote: str) -> None:
    assert located(remote) == remote

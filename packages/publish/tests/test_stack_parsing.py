import os
import stat
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest

from relay_publish.github_app import GitHubApp
from relay_publish.publish import PublishError, PullState
from relay_publish.stack_pulls import (
    OPENED_UNREAD,
    NothingToMergeError,
    StackCli,
    rest_pull,
)
from relay_publish.transport import _errors

REPOSITORY = "sean-reid/relay"
SHA = "a" * 40


def item(**changes: Any) -> dict[str, Any]:
    base = {
        "html_url": "https://github.test/sean-reid/relay/pull/1",
        "state": "open",
        "merged_at": None,
        "merge_commit_sha": SHA,
        "head": {"sha": SHA, "ref": "relay/x"},
        "base": {"ref": "main"},
        "number": 1,
        "title": "t",
        "body": "b",
    }
    return base | changes


class Reply:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.links: dict[str, Any] = {}

    def json(self) -> Any:
        return self.payload


class Canned:
    """Stands in for the API client: answers every request with one payload."""

    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def send(self, *args: Any, **kwargs: Any) -> Reply:
        return Reply(self.payload)


def app(payload: Any) -> GitHubApp:
    client = GitHubApp("token")
    client._api = Canned(payload)  # type: ignore[assignment]
    return client


@pytest.mark.parametrize("field", ["base", "title", "body", "number", "merge_commit_sha"])
def test_null_optional_fields_read_as_empty(field: str) -> None:
    found = rest_pull(item(**{field: None}))
    assert found.state is PullState.OPEN
    assert found.merge_commit_sha is None


def test_a_null_or_wrong_typed_nested_object_reads_as_empty() -> None:
    found = rest_pull(item(base=None, head={"sha": SHA, "ref": 5}))
    assert (found.base, found.head_ref, found.head) == ("", "", SHA)
    assert rest_pull(item(base="main")).base == ""


def test_a_merged_pull_request_keeps_its_merge_commit() -> None:
    found = rest_pull(item(merged_at="2026-11-26T09:30:00Z", state="closed"))
    assert (found.merged, found.merge_commit_sha) == (True, SHA)


@pytest.mark.parametrize("missing", ["html_url", "state", "merged_at"])
def test_a_missing_required_field_is_a_publish_error(missing: str) -> None:
    broken = {key: value for key, value in item().items() if key != missing}
    with pytest.raises(PublishError):
        app([broken]).find(REPOSITORY, "relay/x", "main")
    with pytest.raises(PublishError):
        app(broken).pull(REPOSITORY, 1)


def test_a_missing_head_sha_is_a_publish_error() -> None:
    for head in (None, {}, {"ref": "x"}):
        with pytest.raises(PublishError):
            app(item(head=head)).pull(REPOSITORY, 1)
        with pytest.raises(PublishError):
            app([item(head=head)]).find(REPOSITORY, "relay/x", "main")


def test_a_list_item_and_a_single_pull_request_with_a_null_base_are_read() -> None:
    (listed,) = app([item(base=None)]).find(REPOSITORY, "relay/x", "main")
    assert listed.base == ""
    assert app(item(base=None)).pull(REPOSITORY, 1).base == ""


def test_an_open_reply_holding_only_the_url_still_returns_the_url() -> None:
    url = "https://github.test/sean-reid/relay/pull/9"
    client = app({"html_url": url})
    assert client.open(REPOSITORY, "relay/x", "main", "t", "b") == url
    with pytest.raises(PublishError):
        client.open_pull(REPOSITORY, "relay/x", "main", "t", "b")


def test_an_open_reply_without_a_url_is_a_publish_error() -> None:
    payloads: list[Any] = [{}, [], None]
    for payload in payloads:
        with pytest.raises(PublishError):
            app(payload).open(REPOSITORY, "relay/x", "main", "t", "b")


def _errors_of(payload: Any) -> tuple[tuple[str, str, str], ...]:
    return _errors(httpx2.Response(422, json=payload), set())


def test_error_entries_are_read_as_resource_code_message() -> None:
    entries = [{"resource": "PullRequest", "code": "custom", "message": "No commits"}]
    assert _errors_of({"errors": entries}) == (("PullRequest", "custom", "No commits"),)
    assert _errors_of({"errors": [{"code": "invalid"}]}) == (("", "invalid", ""),)


def test_string_entries_and_non_lists_and_no_errors_read_as_none() -> None:
    assert _errors_of({"errors": ["a string"]}) == ()
    payloads: list[Any] = [{"errors": "text"}, {"errors": 5}, {"errors": {"a": 1}}, {}, [1], "x"]
    for payload in payloads:
        assert _errors_of(payload) == ()


def test_a_credential_in_an_error_entry_is_redacted() -> None:
    entries = [{"resource": "r", "code": "c", "message": "m token-1"}]
    response = httpx2.Response(422, json={"errors": entries})
    assert _errors(response, {"token-1"}) == (("r", "c", "m [redacted]"),)


GH = """\
import os, sys
verb = sys.argv[2]
if verb == "create":
    if os.environ["GH_CREATE"] == "url":
        print(os.environ["GH_URL"])
    else:
        sys.exit(os.environ["GH_ERROR"])
elif verb == "view":
    sys.exit("could not resolve")
"""


@pytest.fixture
def gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StackCli:
    script = tmp_path / "bin" / "gh"
    script.parent.mkdir()
    script.write_text(f"#!{sys.executable}\n{GH}")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    return StackCli()


def test_a_created_url_without_a_number_is_a_publish_error(
    gh: StackCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_CREATE", "url")
    monkeypatch.setenv("GH_URL", "https://github.test/sean-reid/relay/pulls")
    with pytest.raises(PublishError, match="without a number"):
        gh.open_pull(REPOSITORY, "relay/x", "main", "t", "b")


def test_a_failed_read_after_a_create_says_the_pull_request_exists(
    gh: StackCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_CREATE", "url")
    monkeypatch.setenv("GH_URL", "https://github.test/sean-reid/relay/pull/7")
    with pytest.raises(PublishError) as raised:
        gh.open_pull(REPOSITORY, "relay/x", "main", "t", "b")
    assert str(raised.value) == OPENED_UNREAD


def test_the_no_commits_phrase_counts_only_at_the_start_of_an_error_line(
    gh: StackCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_CREATE", "error")
    monkeypatch.setenv("GH_ERROR", "GraphQL: No commits between main and relay/x")
    with pytest.raises(NothingToMergeError):
        gh.open_pull(REPOSITORY, "relay/x", "main", "t", "b")
    monkeypatch.setenv("GH_ERROR", "GraphQL: Head sha is blank, No commits between main and x")
    with pytest.raises(PublishError) as raised:
        gh.open_pull(REPOSITORY, "relay/x", "main", "t", "b")
    assert not isinstance(raised.value, NothingToMergeError)

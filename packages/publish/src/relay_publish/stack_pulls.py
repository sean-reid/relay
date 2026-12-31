"""The GitHub surface for landing a run in steps: read a pull request, edit its body, comment on it."""

import contextlib
import json
import re
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol

from relay_publish.publish import (
    Found,
    GitHubCli,
    PublishError,
    PullRequests,
    PullState,
    RefusedError,
    _gh,
    _plain_git,
    _remote_head,
    ranked,
    refuse_option_like,
)
from relay_publish.transport import Api, ApiError
from relay_store.gitio import git

DIVERGED = (
    "the remote branch holds commits that what was pushed does not contain; nothing was pushed"
)
NO_COMMITS = "No commits between"
OPENED_UNREAD = (
    "the pull request was opened and could not be read back; look it up before opening another"
)
COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
CLI_FIELDS = "number,url,state,title,body,baseRefName,headRefName,headRefOid,mergedAt,mergeCommit"


class NothingToMergeError(RefusedError):
    """GitHub refused a pull request because its head adds no commits to its base."""


class StackPulls(PullRequests, Protocol):
    """Give the landing code `StackCli` or the App client; `GitHubCli` has none of these calls.

    `find`, `pull` and `open_pull` refresh the body that `edit_body` compares against.
    """

    def pull(self, repository: str, number: int) -> Found:
        """The pull request as GitHub holds it now; this refreshes the body `edit_body` compares."""
        ...

    def open_pull(self, repository: str, head: str, base: str, title: str, body: str) -> Found:
        """Open a pull request and return it, noting its body; `NothingToMergeError` if empty."""
        ...

    def edit_body(self, repository: str, number: int, body: str) -> bool:
        """Skipped (False) when the body equals what this client last read or wrote."""
        ...

    def comment(self, repository: str, number: int, body: str) -> str:
        """Add one comment to the pull request and return its URL."""
        ...


class Bodies:
    """The body each pull request had when this client last read or wrote it."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, int], str] = {}

    def note(self, repository: str, pull: Found) -> Found:
        if pull.number:
            self._seen[(repository, pull.number)] = pull.body
        return pull

    def same(self, repository: str, number: int, body: str) -> bool:
        return self._seen.get((repository, number)) == body

    def set(self, repository: str, number: int, body: str) -> None:
        self._seen[(repository, number)] = body


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _inside(item: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = item.get(key)
    return value if isinstance(value, Mapping) else {}


def rest_pull(item: Mapping[str, Any]) -> Found:
    """A pull request as the REST API describes it.

    The url, state, `merged_at` and head sha are required; the rest read as empty when absent.
    """
    merged_at = item["merged_at"]
    if merged_at:
        state = PullState.MERGED
    else:
        state = PullState.OPEN if item["state"] == "open" else PullState.CLOSED
    number = item.get("number")
    return Found(
        str(item["html_url"]),
        state,
        str(item["head"]["sha"]),
        number=number if isinstance(number, int) else 0,
        base=_text(_inside(item, "base").get("ref")),
        head_ref=_text(_inside(item, "head").get("ref")),
        title=_text(item.get("title")),
        body=_text(item.get("body")),
        merged=bool(merged_at),
        merged_at=str(merged_at) if merged_at else None,
        merge_commit_sha=_text(item.get("merge_commit_sha")) or None if merged_at else None,
    )


def nothing_to_merge(error: ApiError) -> bool:
    """A 422 whose own error list says the pull request has no commits to land."""
    return error.status == 422 and any(
        resource == "PullRequest" and code == "custom" and message.startswith(NO_COMMITS)
        for resource, code, message in error.errors
    )


def head_unseen(error: ApiError) -> bool:
    """A 422 on an invalid or missing head or base, which GitHub can answer just after a push."""
    return error.status == 422 and any(
        resource == "PullRequest" and code in {"invalid", "missing_field"}
        for resource, code, _ in error.errors
    )


def _refused_open(error: ApiError) -> ApiError:
    """`error` as a sentence with GitHub's own reasons and no route."""
    reasons = "; ".join(
        message or f"{resource} {code}".strip() for resource, code, message in error.errors
    )
    return ApiError(
        f"GitHub refused to open the pull request ({error.status}): {reasons}",
        error.status,
        error.rate_limited,
        error.retry_after,
        errors=error.errors,
    )


def rest_open(
    api: Api, repository: str, head: str, base: str, title: str, body: str
) -> Mapping[str, Any]:
    """The new pull request as GitHub returned it; `NothingToMergeError` when head adds nothing."""
    try:
        response = api.send(
            "POST",
            f"/repos/{repository}/pulls",
            {"title": title, "head": head, "base": base, "body": body},
        )
    except ApiError as error:
        if nothing_to_merge(error):
            raise NothingToMergeError(
                f"{head} has no commits that {base} lacks, so no pull request was opened"
            ) from None
        if error.status == 422 and error.errors:
            raise _refused_open(error) from None
        raise
    try:
        item = response.json()
    except ValueError:
        raise PublishError("GitHub did not return the new pull request") from None
    if not isinstance(item, Mapping):
        raise PublishError("GitHub did not return the new pull request")
    return item


def rest_opened_url(item: Mapping[str, Any]) -> str:
    try:
        return str(item["html_url"])
    except KeyError:
        raise PublishError("GitHub did not return the new pull request's URL") from None


def rest_opened(item: Mapping[str, Any]) -> Found:
    try:
        return rest_pull(item)
    except (KeyError, TypeError):
        raise PublishError("GitHub did not return the new pull request") from None


def rest_edit_body(api: Api, repository: str, number: int, body: str) -> None:
    api.send("PATCH", f"/repos/{repository}/pulls/{number}", {"body": body})


def rest_comment(api: Api, repository: str, number: int, body: str) -> str:
    response = api.send("POST", f"/repos/{repository}/issues/{number}/comments", {"body": body})
    try:
        return str(response.json()["html_url"])
    except (ValueError, KeyError, TypeError):
        raise PublishError("GitHub did not return the new comment's URL") from None


def cli_pull(item: Mapping[str, Any]) -> Found:
    """A pull request as `gh ... --json` prints it."""
    state = PullState(str(item["state"]).lower())
    url = str(item["url"])
    merge = item.get("mergeCommit") or {}
    return Found(
        url,
        state,
        str(item["headRefOid"]),
        number=int(item.get("number") or url.rstrip("/").rpartition("/")[2]),
        base=str(item.get("baseRefName", "")),
        head_ref=str(item.get("headRefName", "")),
        title=str(item.get("title") or ""),
        body=str(item.get("body") or ""),
        merged=state is PullState.MERGED,
        merged_at=item.get("mergedAt") or None,
        merge_commit_sha=merge.get("oid") or None if state is PullState.MERGED else None,
    )


def _no_commits(message: str) -> bool:
    """True when a line of gh's error output opens with the no-commits phrase."""
    lines = message.partition(" failed: ")[2].splitlines()
    return any(line.strip().removeprefix("GraphQL: ").startswith(NO_COMMITS) for line in lines)


@contextlib.contextmanager
def _body_file(body: str) -> Iterator[str]:
    with tempfile.TemporaryDirectory(prefix="relay-pr-") as directory:
        path = Path(directory) / "body.md"
        path.write_text(body, encoding="utf-8")
        yield str(path)


class StackCli(GitHubCli):
    """`gh` with the calls a stacked landing needs, signed in as whoever runs this.

    Comments use whatever the signed-in account may do. `gh` reports nothing structured for a
    422, so the no-commits refusal is recognised by `gh`'s own phrase.
    """

    def __init__(self) -> None:
        self._bodies = Bodies()

    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
        listing = _gh(
            "pr",
            "list",
            "--repo",
            repository,
            "--head",
            head,
            "--base",
            base,
            "--state",
            "all",
            "--json",
            CLI_FIELDS,
        )
        try:
            items = json.loads(listing)
            return ranked(self._bodies.note(repository, cli_pull(item)) for item in items)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise PublishError(
                f"gh pr list printed something unexpected: {listing[:200]}"
            ) from None

    def pull(self, repository: str, number: int) -> Found:
        printed = _gh("pr", "view", str(number), "--repo", repository, "--json", CLI_FIELDS)
        try:
            return self._bodies.note(repository, cli_pull(json.loads(printed)))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise PublishError(
                f"gh pr view printed something unexpected: {printed[:200]}"
            ) from None

    def open_pull(self, repository: str, head: str, base: str, title: str, body: str) -> Found:
        try:
            url = super().open(repository, head, base, title, body)
        except PublishError as error:
            if _no_commits(str(error)):
                raise NothingToMergeError(
                    f"{head} has no commits that {base} lacks, so no pull request was opened"
                ) from None
            raise
        tail = url.rstrip("/").rpartition("/")[2]
        if not tail.isdigit():
            raise PublishError(f"gh pr create printed a URL without a number: {url[:200]}")
        try:
            return self.pull(repository, int(tail))
        except PublishError:
            raise PublishError(OPENED_UNREAD) from None

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        return self.open_pull(repository, head, base, title, body).url

    def edit_body(self, repository: str, number: int, body: str) -> bool:
        if self._bodies.same(repository, number, body):
            return False
        with _body_file(body) as path:
            _gh("pr", "edit", str(number), "--repo", repository, "--body-file", path)
        self._bodies.set(repository, number, body)
        return True

    def comment(self, repository: str, number: int, body: str) -> str:
        with _body_file(body) as path:
            done = _gh("pr", "comment", str(number), "--repo", repository, "--body-file", path)
        return done.strip().split()[-1] if done.strip() else ""


def push_plain(
    repo: Path, remote: str, head: str, branch: str, env: Mapping[str, str] | None
) -> None:
    """Push `head` to `branch` without force; a branch that holds more than `head` is refused."""
    if not COMMIT_ID.fullmatch(head):
        raise PublishError("push_plain takes a full commit id, so nothing was pushed")
    refuse_option_like(remote)
    ref = f"refs/heads/{branch}"
    existing = _remote_head(repo, remote, ref, env)
    if existing == head:
        return
    if existing is not None and not _contains(repo, head, existing):
        raise RefusedError(DIVERGED)
    _plain_git(repo, env, "push", "--quiet", "--", remote, f"{head}:{ref}")


def _contains(repo: Path, head: str, commit: str) -> bool:
    """True when `commit` is `head` or one of its ancestors; False too when this repo lacks it."""
    return git(repo, "merge-base", "--is-ancestor", commit, head, check=False).returncode == 0

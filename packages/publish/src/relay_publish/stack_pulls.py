"""The GitHub surface for landing a run in steps: read a pull request, edit its body, comment on it."""

import contextlib
import json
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

DIVERGED = "the remote branch holds commits the pushed head does not contain; nothing was pushed"
NO_COMMITS = "No commits between"
CLI_FIELDS = "number,url,state,title,body,baseRefName,headRefName,headRefOid,mergedAt,mergeCommit"


class NothingToMergeError(RefusedError):
    """GitHub refused a pull request because its head adds no commits to its base."""


class StackPulls(PullRequests, Protocol):
    def pull(self, repository: str, number: int) -> Found:
        """The pull request as GitHub holds it now."""
        ...

    def open_pull(self, repository: str, head: str, base: str, title: str, body: str) -> Found:
        """Open a pull request and return it; `NothingToMergeError` when head adds nothing."""
        ...

    def edit_body(self, repository: str, number: int, body: str) -> bool:
        """Change the body and nothing else; False, with no request, when it already matches."""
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


def rest_pull(item: Mapping[str, Any]) -> Found:
    """A pull request as the REST API describes it."""
    merged_at = item["merged_at"]
    if merged_at:
        state = PullState.MERGED
    else:
        state = PullState.OPEN if item["state"] == "open" else PullState.CLOSED
    return Found(
        str(item["html_url"]),
        state,
        str(item["head"]["sha"]),
        number=int(item.get("number") or 0),
        base=str(item.get("base", {}).get("ref", "")),
        head_ref=str(item["head"].get("ref", "")),
        title=str(item.get("title") or ""),
        body=str(item.get("body") or ""),
        merged=bool(merged_at),
        merged_at=str(merged_at) if merged_at else None,
        merge_commit_sha=item.get("merge_commit_sha") or None,
    )


def nothing_to_merge(error: ApiError) -> bool:
    """A 422 whose own error list says the pull request has no commits to land."""
    return error.status == 422 and any(
        resource == "PullRequest" and code == "custom" and message.startswith(NO_COMMITS)
        for resource, code, message in error.errors
    )


def rest_open(api: Api, repository: str, head: str, base: str, title: str, body: str) -> Found:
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
        raise
    try:
        return rest_pull(response.json())
    except (ValueError, KeyError, TypeError, AttributeError):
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
        merge_commit_sha=merge.get("oid") or None,
    )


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
            if NO_COMMITS in str(error):
                raise NothingToMergeError(
                    f"{head} has no commits that {base} lacks, so no pull request was opened"
                ) from None
            raise
        return self.pull(repository, int(url.rstrip("/").rpartition("/")[2]))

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

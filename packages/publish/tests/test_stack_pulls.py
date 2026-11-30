import os
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fake_github import TOKEN, FakeGitHub, Reply

from relay_publish.github_app import GitHubApp
from relay_publish.publish import Found, PublishError, PullState
from relay_publish.stack_pulls import NothingToMergeError, StackCli, StackPulls

REPOSITORY = "sean-reid/relay"
FEATURE = "relay/run-abcd1234/m1"

SHIM = """\
import json, os, sys, urllib.error, urllib.request

API, TOKEN = os.environ["SHIM_API"], os.environ["SHIM_TOKEN"]


def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
    request = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def option(name):
    return sys.argv[sys.argv.index(name) + 1]


def shown(pull):
    merge = pull["merge_commit_sha"]
    return {
        "number": pull["number"],
        "url": pull["html_url"],
        "state": "MERGED" if pull["merged_at"] else pull["state"].upper(),
        "title": pull["title"],
        "body": pull["body"] or "",
        "baseRefName": pull["base"]["ref"],
        "headRefName": pull["head"]["ref"],
        "headRefOid": pull["head"]["sha"],
        "mergedAt": pull["merged_at"],
        "mergeCommit": {"oid": merge} if merge else None,
    }


def text():
    return open(option("--body-file")).read()


repo = option("--repo")
verb = sys.argv[2]
if verb == "list":
    owner = repo.split("/")[0]
    query = f"?head={owner}:{option('--head')}&base={option('--base')}&state=all&per_page=100"
    status, pulls = call("GET", f"/repos/{repo}/pulls{query}")
    print(json.dumps([shown(pull) for pull in pulls]))
elif verb == "view":
    status, pull = call("GET", f"/repos/{repo}/pulls/{sys.argv[3]}")
    print(json.dumps(shown(pull)))
elif verb == "create":
    payload = {
        "head": option("--head"),
        "base": option("--base"),
        "title": option("--title"),
        "body": text(),
    }
    status, pull = call("POST", f"/repos/{repo}/pulls", payload)
    if status == 201:
        print(pull["html_url"])
    elif any("No commits" in e.get("message", "") for e in pull.get("errors", [])):
        sys.exit(f"GraphQL: No commits between {payload['base']} and {payload['head']}")
    else:
        sys.exit("GraphQL: " + pull["message"])
elif verb == "edit":
    status, pull = call("PATCH", f"/repos/{repo}/pulls/{sys.argv[3]}", {"body": text()})
elif verb == "comment":
    status, said = call("POST", f"/repos/{repo}/issues/{sys.argv[3]}/comments", {"body": text()})
    print(said["html_url"])
else:
    sys.exit("unknown " + verb)
if status >= 300 and verb not in ("create",):
    sys.exit(f"HTTP {status}")
"""


@dataclass
class World:
    """A bare repository standing in for GitHub's, and a clone that pushes to it."""

    bare: Path
    work: Path

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.work), *args], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    def commit(self, name: str) -> str:
        (self.work / name).write_text(name)
        self.git("add", name)
        self.git("commit", "--quiet", "--message", name)
        return self.git("rev-parse", "HEAD")

    def push(self, source: str, branch: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                "-C",
                str(self.work),
                "push",
                "--quiet",
                "origin",
                f"{source}:refs/heads/{branch}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def remote(self, branch: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.bare), "rev-parse", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip()


@pytest.fixture
def world(github: FakeGitHub, tmp_path: Path) -> World:
    bare = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "--quiet", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "--quiet", str(work)], check=True)
    made = World(bare, work)
    made.git("remote", "add", "origin", str(bare))
    made.commit("base")
    assert made.push("main", "main").returncode == 0
    github.attach(REPOSITORY, bare)
    return made


@pytest.fixture(params=["app", "cli"])
def pulls(
    request: pytest.FixtureRequest,
    github: FakeGitHub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> StackPulls:
    if request.param == "app":
        return GitHubApp(TOKEN, github.url, github.clock.sleep)
    shim = tmp_path / "bin" / "gh"
    shim.parent.mkdir()
    shim.write_text(f"#!{sys.executable}\n{SHIM}")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SHIM_API", github.url)
    monkeypatch.setenv("SHIM_TOKEN", TOKEN)
    return StackCli()


def feature(world: World, *names: str) -> str:
    """Branch FEATURE off main with one commit per name, pushed; its tip."""
    world.git("switch", "--quiet", "--create", "feature", "main")
    for name in names:
        world.commit(name)
    assert world.push("feature", FEATURE).returncode == 0
    return world.git("rev-parse", "HEAD")


def open_feature(pulls: StackPulls, world: World, *names: str) -> tuple[Found, str]:
    tip = feature(world, *(names or ("one",)))
    return pulls.open_pull(REPOSITORY, FEATURE, "main", "first step", "the step body"), tip


def test_an_opened_pull_request_carries_every_fact_a_caller_needs(
    pulls: StackPulls, world: World
) -> None:
    opened, tip = open_feature(pulls, world)
    assert opened.number == 1
    assert (opened.state, opened.merged, opened.merged_at, opened.merge_commit_sha) == (
        PullState.OPEN,
        False,
        None,
        None,
    )
    assert (opened.head, opened.head_ref, opened.base) == (tip, FEATURE, "main")
    assert (opened.title, opened.body) == ("first step", "the step body")
    assert opened.url == "https://github.test/sean-reid/relay/pull/1"


def test_open_still_returns_the_url_and_find_returns_the_same_facts(
    pulls: StackPulls, world: World
) -> None:
    opened, _ = open_feature(pulls, world)
    (listed,) = pulls.find(REPOSITORY, FEATURE, "main")
    assert pulls.pull(REPOSITORY, 1) == listed == opened
    for found in (listed, pulls.pull(REPOSITORY, 1)):
        assert (found.number, found.base, found.head_ref, found.body) == (
            1,
            "main",
            FEATURE,
            "the step body",
        )


def test_an_open_pull_request_reports_no_merge_commit_though_github_holds_a_test_one(
    pulls: StackPulls, world: World, github: FakeGitHub
) -> None:
    opened, tip = open_feature(pulls, world)
    assert github._item(github.pulls[0])["merge_commit_sha"]
    (listed,) = pulls.find(REPOSITORY, FEATURE, "main")
    for found in (opened, listed, pulls.pull(REPOSITORY, 1)):
        assert (found.merged, found.merged_at, found.merge_commit_sha) == (False, None, None)
    assert world.push("feature", "main").returncode == 0
    assert pulls.pull(REPOSITORY, 1).merge_commit_sha == tip


def test_a_milestone_pull_request_is_told_from_the_index_one_by_its_base(
    pulls: StackPulls, world: World, github: FakeGitHub
) -> None:
    world.git("switch", "--quiet", "--create", "integration", "main")
    world.commit("integration")
    assert world.push("integration", "relay/run-abcd1234/integration").returncode == 0
    feature(world, "one")
    inside = pulls.open_pull(
        REPOSITORY, FEATURE, "relay/run-abcd1234/integration", "milestone", "m1"
    )
    index = pulls.open_pull(REPOSITORY, "relay/run-abcd1234/integration", "main", "index", "all")
    assert (inside.number, inside.base) == (1, "relay/run-abcd1234/integration")
    assert (index.number, index.base) == (2, "main")


def test_open_returns_the_url_of_the_new_pull_request(pulls: StackPulls, world: World) -> None:
    feature(world, "one")
    assert pulls.open(REPOSITORY, FEATURE, "main", "t", "b") == (
        "https://github.test/sean-reid/relay/pull/1"
    )


def test_editing_the_body_sends_the_body_alone_and_leaves_the_rest(
    pulls: StackPulls, world: World, github: FakeGitHub
) -> None:
    open_feature(pulls, world)
    sent = len(github.requests)
    assert pulls.edit_body(REPOSITORY, 1, "a new body") is True
    (patch,) = [seen for seen in github.requests[sent:] if seen.method == "PATCH"]
    assert patch.path == "/repos/sean-reid/relay/pulls/1"
    assert patch.body == {"body": "a new body"}
    again = pulls.pull(REPOSITORY, 1)
    assert (again.title, again.base, again.state, again.body) == (
        "first step",
        "main",
        PullState.OPEN,
        "a new body",
    )


def test_a_body_that_matches_the_one_read_sends_nothing(
    pulls: StackPulls, world: World, github: FakeGitHub
) -> None:
    open_feature(pulls, world)
    assert pulls.pull(REPOSITORY, 1).body == "the step body"
    sent = len(github.requests)
    assert pulls.edit_body(REPOSITORY, 1, "the step body") is False
    assert len(github.requests) == sent
    assert pulls.edit_body(REPOSITORY, 1, "changed") is True
    assert pulls.edit_body(REPOSITORY, 1, "changed") is False
    assert [seen.method for seen in github.requests[sent:]] == ["PATCH"]


def test_a_comment_is_one_issue_comment_on_the_pull_request(
    pulls: StackPulls, world: World, github: FakeGitHub
) -> None:
    open_feature(pulls, world)
    url = pulls.comment(REPOSITORY, 1, "milestone one landed")
    assert url.startswith("https://github.test/sean-reid/relay/pull/1")
    assert github.comments == {(REPOSITORY, 1): ["milestone one landed"]}
    last = github.requests[-1]
    assert (last.method, last.path) == ("POST", "/repos/sean-reid/relay/issues/1/comments")
    assert last.body == {"body": "milestone one landed"}


def test_a_fast_forward_push_to_the_base_marks_the_pull_request_merged(
    pulls: StackPulls, world: World
) -> None:
    _, tip = open_feature(pulls, world)
    assert pulls.pull(REPOSITORY, 1).merged is False
    assert world.push("feature", "main").returncode == 0
    merged = pulls.pull(REPOSITORY, 1)
    assert (merged.state, merged.merged, merged.merge_commit_sha) == (PullState.MERGED, True, tip)
    assert merged.merged_at
    assert pulls.find(REPOSITORY, FEATURE, "main")[0].state is PullState.MERGED


def test_a_merge_commit_that_contains_the_head_marks_it_merged_with_that_commit(
    pulls: StackPulls, world: World
) -> None:
    _, tip = open_feature(pulls, world)
    world.git("switch", "--quiet", "--create", "landing", "main")
    world.commit("other")
    world.git("merge", "--quiet", "--no-ff", "--message", "merge", "feature")
    merge = world.git("rev-parse", "HEAD")
    assert world.push("landing", "main").returncode == 0
    merged = pulls.pull(REPOSITORY, 1)
    assert (merged.merged, merged.merge_commit_sha) == (True, merge)
    assert merge != tip


def test_a_base_holding_only_an_ancestor_of_the_head_leaves_it_open(
    pulls: StackPulls, world: World
) -> None:
    open_feature(pulls, world, "one", "two")
    assert world.push("feature~1", "main").returncode == 0
    waiting = pulls.pull(REPOSITORY, 1)
    assert (waiting.state, waiting.merged, waiting.merged_at, waiting.merge_commit_sha) == (
        PullState.OPEN,
        False,
        None,
        None,
    )


def test_a_head_with_no_commits_over_its_base_is_nothing_to_merge(
    pulls: StackPulls, world: World, github: FakeGitHub
) -> None:
    assert world.push("main", FEATURE).returncode == 0
    with pytest.raises(NothingToMergeError) as raised:
        pulls.open_pull(REPOSITORY, FEATURE, "main", "empty", "body")
    assert "relay/run-abcd1234/m1" in str(raised.value)
    assert github.pulls == []


def test_any_other_refusal_is_not_nothing_to_merge(pulls: StackPulls, world: World) -> None:
    with pytest.raises(PublishError) as raised:
        pulls.open_pull(REPOSITORY, "relay/no-such-branch", "main", "t", "b")
    assert not isinstance(raised.value, NothingToMergeError)


def test_the_bare_repository_refuses_a_push_that_is_not_a_fast_forward(world: World) -> None:
    world.git("switch", "--quiet", "--create", "other", "main")
    world.commit("diverged")
    assert world.push("other", "main").returncode == 0
    before = world.remote("main")
    world.git("switch", "--quiet", "--create", "stale", "main")
    world.commit("stale")
    refused = world.push("stale", "main")
    assert refused.returncode != 0
    assert world.remote("main") == before


def test_the_bare_repository_refuses_a_forced_push(world: World) -> None:
    world.git("switch", "--quiet", "--create", "other", "main")
    world.commit("diverged")
    assert world.push("other", "main").returncode == 0
    before = world.remote("main")
    world.git("switch", "--quiet", "--create", "rewrite", "main")
    world.commit("rewrite")
    forced = subprocess.run(
        ["git", "-C", str(world.work), "push", "--force", "origin", "rewrite:refs/heads/main"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert forced.returncode != 0
    assert world.remote("main") == before


def test_no_credential_reaches_an_error_or_a_log_line(
    world: World, github: FakeGitHub, capfd: pytest.CaptureFixture[str]
) -> None:
    app = GitHubApp(TOKEN, github.url, github.clock.sleep)
    leaking = Reply(
        422,
        f"Validation Failed {TOKEN}",
        errors=[{"resource": "PullRequest", "code": "custom", "message": f"bad {TOKEN}"}],
    )
    attempts: list[Callable[[], Any]] = [
        lambda: app.open_pull(REPOSITORY, "relay/missing", "main", "t", "b"),
        lambda: app.pull(REPOSITORY, 99),
        lambda: app.comment(REPOSITORY, 99, "text"),
        lambda: app.edit_body(REPOSITORY, 99, "text"),
    ]
    for attempt in attempts:
        github.script(leaking)
        with pytest.raises(PublishError) as raised:
            attempt()
        error = raised.value
        message = [str(error), repr(error)]
        assert "[redacted]" in str(error)
        entries = [part for entry in getattr(error, "errors", ()) for part in entry]
        assert any("[redacted]" in part for part in entries)
        for text in message + entries:
            assert TOKEN not in text
    seen = capfd.readouterr()
    assert TOKEN not in seen.out + seen.err

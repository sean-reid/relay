import stat
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from relay_publish import stack_pulls
from relay_publish.publish import PublishError, RefusedError, push_environment
from relay_publish.publish import _plain_git as real_git
from relay_publish.publish import _remote_head as remote_head
from relay_publish.stack_pulls import DIVERGED, push_plain

TOKEN = "ghs_installation_token_for_tests"


class Pair:
    def __init__(self, root: Path) -> None:
        self.bare = root / "remote.git"
        self.work = root / "work"
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.bare)], check=True)
        subprocess.run(["git", "init", "--quiet", str(self.work)], check=True)
        subprocess.run(
            ["git", "-C", str(self.bare), "config", "receive.denyNonFastForwards", "true"],
            check=True,
        )
        self.git("remote", "add", "origin", str(self.bare))
        self.commit("base")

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

    def remote(self, branch: str) -> str:
        done = subprocess.run(
            [
                "git",
                "-C",
                str(self.bare),
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip()


def recorded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """The arguments of every git command push_plain runs; the commands still run."""
    sent: list[tuple[str, ...]] = []

    def run(repo: Path, env: Mapping[str, str] | None, *args: str) -> str:
        sent.append(args)
        return real_git(repo, env, *args)

    monkeypatch.setattr(stack_pulls, "_plain_git", run)
    return sent


@pytest.fixture
def pair(tmp_path: Path) -> Pair:
    return Pair(tmp_path)


def push(pair: Pair, head: str, branch: str = "relay/run-abcd1234/m1") -> None:
    push_plain(pair.work, str(pair.bare), head, branch, None)


def test_a_new_branch_is_pushed(pair: Pair) -> None:
    head = pair.git("rev-parse", "HEAD")
    push(pair, head)
    assert pair.remote("relay/run-abcd1234/m1") == head


def test_a_branch_that_the_head_extends_is_fast_forwarded(pair: Pair) -> None:
    first = pair.git("rev-parse", "HEAD")
    push(pair, first)
    second = pair.commit("two")
    push(pair, second)
    assert pair.remote("relay/run-abcd1234/m1") == second


def test_a_branch_already_at_the_head_is_left_alone(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = pair.git("rev-parse", "HEAD")
    push(pair, head)
    sent = recorded(monkeypatch)
    push(pair, head)
    assert not any(args[0] == "push" for args in sent)


def test_a_branch_holding_commits_the_head_lacks_is_refused_and_not_touched(pair: Pair) -> None:
    pair.git("switch", "--quiet", "--create", "a")
    ahead = pair.commit("ahead")
    push(pair, ahead)
    pair.git("switch", "--quiet", "--create", "b", "HEAD~1")
    other = pair.commit("other")
    with pytest.raises(RefusedError) as raised:
        push(pair, other)
    assert str(raised.value) == DIVERGED
    assert str(raised.value) == (
        "the remote branch holds commits that are not in the commit relay was about to push; "
        "nothing was pushed"
    )
    assert pair.remote("relay/run-abcd1234/m1") == ahead


def test_a_remote_commit_this_clone_does_not_hold_is_refused(pair: Pair, tmp_path: Path) -> None:
    base = pair.git("rev-parse", "HEAD")
    push(pair, base, "main")
    elsewhere = tmp_path / "elsewhere"
    subprocess.run(["git", "clone", "--quiet", str(pair.bare), str(elsewhere)], check=True)
    (elsewhere / "x").write_text("x")
    for args in (["add", "x"], ["commit", "--quiet", "--message", "x"], ["push", "--quiet"]):
        subprocess.run(["git", "-C", str(elsewhere), *args], check=True)
    before = pair.remote("main")
    assert before != base
    with pytest.raises(RefusedError) as raised:
        push(pair, base, "main")
    assert str(raised.value) == DIVERGED
    assert pair.remote("main") == before


def test_no_force_of_any_kind_is_ever_passed(pair: Pair, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = recorded(monkeypatch)
    push(pair, pair.git("rev-parse", "HEAD"))
    push(pair, pair.commit("two"))
    pushes = [args for args in sent if args[0] == "push"]
    assert len(pushes) == 2
    for args in pushes:
        for argument in args:
            assert not argument.startswith(("--force", "-f", "+"))


def test_a_remote_that_echoes_the_credential_never_leaks_it(pair: Pair, tmp_path: Path) -> None:
    hook = pair.bare / "hooks" / "pre-receive"
    hook.write_text('#!/bin/sh\necho "$GIT_CONFIG_VALUE_1" >&2\nexit 1\n')
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    env = push_environment(TOKEN, tmp_path)
    with pytest.raises(PublishError) as raised:
        push_plain(pair.work, str(pair.bare), pair.git("rev-parse", "HEAD"), "m1", env)
    text = str(raised.value)
    assert "remote:" in text
    assert TOKEN not in text
    assert env["GIT_CONFIG_VALUE_1"] not in text
    assert env["GIT_CONFIG_VALUE_1"].rpartition(" ")[2] not in text


def test_a_remote_that_starts_with_a_dash_is_refused(pair: Pair) -> None:
    with pytest.raises(PublishError):
        push_plain(pair.work, "--upload-pack=x", pair.git("rev-parse", "HEAD"), "m1", None)


@pytest.mark.parametrize("bad", ["+{sha}", "", "main", "HEAD", "{sha}x", "A" * 40])
def test_a_head_that_is_not_a_full_commit_id_is_refused_before_anything_runs(
    pair: Pair, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    sha = pair.git("rev-parse", "HEAD")
    push(pair, sha)
    sent = recorded(monkeypatch)
    remote = pair.remote("relay/run-abcd1234/m1")
    with pytest.raises(PublishError):
        push(pair, bad.format(sha=sha))
    assert sent == []
    assert pair.remote("relay/run-abcd1234/m1") == remote


def test_a_branch_that_moves_between_the_read_and_the_push_is_refused_by_git(
    pair: Pair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = pair.git("rev-parse", "HEAD")
    push(pair, base)
    pair.git("switch", "--quiet", "--create", "mine", base)
    mine = pair.commit("mine")
    pair.git("switch", "--quiet", "--create", "theirs", base)
    theirs = pair.commit("theirs")
    pair.git("push", "--quiet", "origin", "theirs:refs/heads/relay/run-abcd1234/m1")
    reads = iter([base])
    real = remote_head
    monkeypatch.setattr(
        stack_pulls,
        "_remote_head",
        lambda repo, remote, ref, env: next(reads, None) or real(repo, remote, ref, env),
    )
    env = push_environment(TOKEN, tmp_path)
    with pytest.raises(PublishError) as raised:
        push_plain(pair.work, str(pair.bare), mine, "relay/run-abcd1234/m1", env)
    assert not isinstance(raised.value, RefusedError)
    assert pair.remote("relay/run-abcd1234/m1") == theirs
    assert TOKEN not in str(raised.value)
    assert env["GIT_CONFIG_VALUE_1"] not in str(raised.value)

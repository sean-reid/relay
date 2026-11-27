import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from slice_support import SLICE, Submit

from relay_controller.identity import PLACEHOLDER, CommitIdentity, IdentityError
from relay_controller.main import main as controller_main
from relay_controller.workspace import Workspace
from relay_domain.states import RunState
from relay_store.local import LocalStore

BOT = "examplebot[bot] <12345+examplebot[bot]@users.noreply.github.com>"
WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def shown(repo: Path, commit: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%an <%ae>|%cn <%ce>", commit],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def committed(workspace: Workspace, tmp_path: Path) -> str:
    seed = tmp_path / "seed"
    seed.mkdir()
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (["init", "--quiet"], ["commit", "--quiet", "--allow-empty", "-m", "seed"]):
        subprocess.run(
            ["git", "-C", str(seed), *args],
            check=True,
            capture_output=True,
            env={"PATH": "/usr/bin:/bin"}
            | env
            | {
                "GIT_AUTHOR_NAME": "seed",
                "GIT_AUTHOR_EMAIL": "seed@example.com",
                "GIT_COMMITTER_NAME": "seed",
                "GIT_COMMITTER_EMAIL": "seed@example.com",
            },
        )
    head = subprocess.run(
        ["git", "-C", str(seed), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    workspace.root.mkdir(parents=True, exist_ok=True)
    workspace._git(workspace.root, "init", "--quiet", "--bare", str(workspace.repo))
    workspace._git(workspace.repo, "fetch", "--quiet", str(seed), "+HEAD:refs/heads/seed")
    tree = workspace.checkout(head, "attempt")
    (tree / "f.txt").write_text("f\n")
    made = workspace.commit_all(tree, "feat: add f")
    workspace.remove(tree)
    return made


def test_the_default_is_the_placeholder(tmp_path: Path) -> None:
    made = committed(Workspace(tmp_path / "ws", WHEN), tmp_path)
    assert shown(tmp_path / "ws" / "repo.git", made) == (
        "relay <relay@localhost.invalid>|relay <relay@localhost.invalid>"
    )


def test_a_bot_is_author_and_committer_of_candidate_and_merge_commits(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "ws", WHEN, CommitIdentity.parse(BOT))
    made = committed(workspace, tmp_path)
    expected = "examplebot[bot] <12345+examplebot[bot]@users.noreply.github.com>"
    assert shown(workspace.repo, made) == f"{expected}|{expected}"

    tree = workspace.checkout(made, "second")
    (tree / "g.txt").write_text("g\n")
    other = workspace.commit_all(tree, "feat: add g")
    base = workspace._text(workspace.repo, "rev-parse", "refs/heads/seed")
    side = workspace.checkout(base, "third")
    (side / "h.txt").write_text("h\n")
    third = workspace.commit_all(side, "feat: add h")
    merged = workspace.merge(other, third, "merge")
    assert merged not in (other, third, None)
    assert shown(workspace.repo, merged) == f"{expected}|{expected}"


def test_ambient_identity_and_user_config_do_not_reach_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Someone\n\temail = someone@example.com\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("EMAIL", "someone@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "0")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Someone")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "user.email")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "someone@example.com")
    for name in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{name}_NAME", "Someone")
        monkeypatch.setenv(f"GIT_{name}_EMAIL", "someone@example.com")
    for identity in (PLACEHOLDER, CommitIdentity.parse(BOT)):
        workspace = Workspace(tmp_path / identity.name, WHEN, identity)
        made = committed_without_seed_env(workspace)
        assert shown(workspace.repo, made) == f"{identity}|{identity}"


def committed_without_seed_env(workspace: Workspace) -> str:
    workspace.root.mkdir(parents=True, exist_ok=True)
    workspace._git(workspace.root, "init", "--quiet", "--bare", str(workspace.repo))
    tree = workspace.root / "tree"
    workspace._git(workspace.repo, "worktree", "add", "--quiet", "--orphan", str(tree))
    (tree / "f.txt").write_text("f\n")
    return workspace.commit_all(tree, "feat: add f")


@pytest.mark.parametrize(
    "text",
    [
        "Someone <someone@gmail.com>",
        "relay <relay@example.com>",
        "Sean <sean@bigcompany.example>",
        "examplebot[bot] <12345+otherbot[bot]@users.noreply.github.com>",
        "examplebot[bot] <12345+examplebot@users.noreply.github.com>",
        "examplebot <12345+examplebot[bot]@users.noreply.github.com>",
        "examplebot[bot] <examplebot[bot]@users.noreply.github.com>",
        "ExampleBot[bot] <12345+ExampleBot[bot]@users.noreply.github.com>",
        "",
        "relay <relay@localhost.invalid>\n",
        "relay\n <relay@localhost.invalid>",
        "relay <relay@localhost.invalid> <x@example.com>",
        "relay@localhost.invalid",
    ],
)
def test_other_shapes_are_refused(text: str) -> None:
    with pytest.raises(IdentityError, match=r"relay <relay@localhost.invalid> or"):
        CommitIdentity.parse(text)


def test_the_two_shapes_parse() -> None:
    assert CommitIdentity.parse("relay <relay@localhost.invalid>") == PLACEHOLDER
    bot = CommitIdentity.parse(BOT)
    assert (bot.name, bot.email) == (
        "examplebot[bot]",
        "12345+examplebot[bot]@users.noreply.github.com",
    )


def test_the_constructor_applies_the_same_check() -> None:
    with pytest.raises(IdentityError):
        CommitIdentity("Someone", "someone@example.com")


def test_a_refused_flag_exits_before_any_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "script.json"
    script.write_text("{}")
    with pytest.raises(SystemExit) as stop:
        controller_main(
            ["run", "abc", "--script", str(script), "--commit-as", "Someone <someone@gmail.com>"]
        )
    assert stop.value.code == 2
    assert "relay <relay@localhost.invalid> or" in capsys.readouterr().err


def test_a_refused_environment_value_exits_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_COMMIT_AS", "Someone <someone@gmail.com>")
    with pytest.raises(SystemExit) as stop:
        controller_main(["run", "abc", "--script", str(tmp_path / "s.json")])
    assert stop.value.code == 2
    assert "relay <relay@localhost.invalid> or" in capsys.readouterr().err


def test_a_refused_environment_value_exits_even_with_a_valid_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_COMMIT_AS", "Someone <someone@gmail.com>")
    with pytest.raises(SystemExit) as stop:
        controller_main(["run", "abc", "--script", str(tmp_path / "s.json"), "--commit-as", BOT])
    assert stop.value.code == 2
    assert "RELAY_COMMIT_AS" in capsys.readouterr().err


def test_the_flag_wins_over_a_valid_environment_value(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_COMMIT_AS", str(PLACEHOLDER))
    run_id = submit_slice()
    where = ["--store", str(store.root), "--script", str(SLICE / "script.json")]
    assert controller_main(["run", run_id, *where, "--commit-as", BOT]) == 0
    assert head_identity(store, run_id) == f"{BOT}|{BOT}"


def test_an_accepted_flag_reaches_the_candidate_commit(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id = submit_slice()
    where = ["--store", str(store.root), "--script", str(SLICE / "script.json")]
    assert controller_main(["run", run_id, *where, "--commit-as", BOT]) == 0
    assert head_identity(store, run_id) == f"{BOT}|{BOT}"
    assert store.run(run_id).state is RunState.PUBLISHING


def test_the_environment_value_reaches_the_candidate_commit(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_COMMIT_AS", BOT)
    run_id = submit_slice()
    where = ["--store", str(store.root), "--script", str(SLICE / "script.json")]
    assert controller_main(["run", run_id, *where]) == 0
    assert head_identity(store, run_id) == f"{BOT}|{BOT}"


def head_identity(store: LocalStore, run_id: str) -> str:
    candidate = store.candidate(run_id)
    assert candidate is not None
    return shown(store.scratch.workspace(run_id) / "repo.git", candidate.head)


@pytest.mark.parametrize(
    ("slug", "accepted"), [("a" * 39, True), ("a" * 40, False), ("a", True), ("", False)]
)
def test_the_slug_is_at_most_39_characters(slug: str, accepted: bool) -> None:
    text = f"{slug}[bot] <1+{slug}[bot]@users.noreply.github.com>"
    if accepted:
        assert CommitIdentity.parse(text).name == f"{slug}[bot]"
    else:
        with pytest.raises(IdentityError):
            CommitIdentity.parse(text)

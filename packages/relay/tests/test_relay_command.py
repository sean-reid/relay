"""The relay command, its tree and what it shares with the names it sits in front of."""

import json
import os
import re
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.main import get_command
from typer.testing import CliRunner

from relay_app.main import app
from repo_fixture import Repo, isolated_git

BIN = Path(sys.executable).parent
SPEC = {
    "brief": "brief.md",
    "requirements": [{"id": "names-usage", "text": "The README says how to use it."}],
    "tasks": [
        {
            "id": "readme",
            "kind": "code",
            "goal": "Say in the README how to use it.",
            "writable_paths": ["README.md"],
            "checks": ["readme-usage"],
        }
    ],
    "checks": [
        {
            "id": "readme-usage",
            "argv": ["grep", "-q", "usage", "README.md"],
            "timeout_seconds": 30,
            "covers": ["names-usage"],
        }
    ],
}
# Old program -> the names it has under relay.
MOVED = {
    "agentctl": {},
    "relay-cloud": {
        name: f"cloud {name}" for name in ("up", "status", "update", "down", "module", "finish")
    },
    "relay-controller": {
        "run": "dev simulate",
        "loop": "dev simulate-loop",
        "watch": "dev watch",
        "summarise": "dev summarise",
    },
    "relay-worker": {"images": "dev images", "lifecycle": "dev lifecycle"},
    "relay-schema": {"export": "dev schema export", "validate": "dev schema validate"},
}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """No settings, login, AWS account or Docker of this machine's."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("RELAY_", "AWS_"))}
    (tmp_path / "home").mkdir()
    (tmp_path / "env").touch()
    return kept | {
        "HOME": str(tmp_path / "home"),
        "RELAY_ENV_FILE": str(tmp_path / "env"),
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "DOCKER_HOST": "unix:///var/empty/no-docker",
        "COLUMNS": "200",
    }


def done(env: dict[str, str], cwd: Path, *command: str) -> tuple[int, str, str]:
    run = subprocess.run(
        [str(BIN / command[0]), *command[1:]],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return run.returncode, run.stdout, run.stderr


def same(env: dict[str, str], cwd: Path, new: str, old: str, *args: str) -> tuple[int, str, str]:
    """Run `relay NEW ARGS` and `OLD ARGS`, and hold them to one result."""
    under_relay = done(env, cwd, "relay", *new.split(), *args)
    assert under_relay == done(env, cwd, *old.split(), *args)
    return under_relay


def help_of(path: list[str]) -> str:
    result = CliRunner().invoke(app, [*path, "--help"], prog_name="relay", env={"COLUMNS": "200"})
    assert result.exit_code == 0, f"{path}: {result.output}"
    usage = result.output.strip().splitlines()[0]
    assert re.match(rf"(?i)usage: {' '.join(['relay', *path])}( |$)", usage), usage
    return result.output


def choices(help_text: str) -> list[str]:
    """The subcommands an argparse help lists."""
    found = re.search(r"^positional arguments:\n\s+\{([\w,-]+)\}", help_text, re.M)
    return found.group(1).split(",") if found else []


def tree() -> list[str]:
    """Every command under relay, each one's --help run on the way."""
    found: list[str] = []
    root = get_command(app)
    context = root.context_class(root, info_name="relay")

    def walk(command: Any, path: list[str]) -> None:
        text = help_of(path)
        if path:
            found.append(" ".join(path))
        if hasattr(command, "list_commands"):
            for name in command.list_commands(context):
                walk(command.get_command(context, name), [*path, name])
        else:
            for name in choices(text):
                walk(None, [*path, name])

    walk(root, [])
    return found


def test_every_command_of_the_old_names_is_under_relay(env: dict[str, str], tmp_path: Path) -> None:
    reachable = set(tree())
    for program, moved in MOVED.items():
        code, out, err = done(env, tmp_path, program, "--help")
        assert code == 0, err
        names = choices(out) or re.findall(r"^│ ([a-z][\w-]*)", out.split("─ Commands")[1], re.M)
        assert names, out
        for name in names:
            assert moved.get(name, name) in reachable, f"{program} {name}"
    assert {"attempt open", "dev images build", "dev lifecycle beat"} <= reachable


def test_the_help_groups_commands_by_what_they_are_for() -> None:
    panels = re.findall(r"╭─ ([A-Z][\w ]+?) ─", help_of([]))
    assert panels == [
        "Options",
        "Hand off",
        "Run",
        "Follow and steer",
        "Account",
        "Cloud",
        "Development",
    ]


@pytest.fixture
def handoff(env: dict[str, str], tmp_path: Path) -> Path:
    """A checkout with an origin, and a spec for it."""
    (tmp_path / "repo").mkdir()
    with isolated_git(tmp_path / "home"):
        repo = Repo(tmp_path / "repo")
        repo.git("init", "--quiet")
        repo.write("README.md", "# example\n")
        repo.commit("feat: start")
        repo.git("remote", "add", "origin", "git@github.com:octo-org/example.git")
    (tmp_path / "brief.md").write_text("# example\n\nKeep the README.\n")
    (tmp_path / "spec.yaml").write_text(yaml.safe_dump(SPEC))
    return tmp_path


def test_hand_off_commands_answer_as_they_do_under_their_old_names(
    env: dict[str, str], handoff: Path
) -> None:
    write = ("spec.yaml", "--out", "handoff", "--repo", "repo", "--force")
    code, out, err = same(env, handoff, "init", "agentctl init", *write)
    assert code == 0, err
    assert "wrote " in out
    assert done(env, handoff, "relay", "prepare", "handoff", "--repo", "repo")[0] == 0
    code, out, err = same(env, handoff, "vet", "relay-controller vet", "handoff")
    assert code == 0, err
    assert out


def test_run_commands_answer_as_they_do_under_their_old_names(
    env: dict[str, str], tmp_path: Path
) -> None:
    (tmp_path / "script.json").write_text(json.dumps({"tasks": {}}))
    once = ("--script", "script.json", "--month-limit-usd", "1", "--store", "store", "--once")
    code, _, err = done(env, tmp_path, "relay", "loop", *once)
    old = done(env, tmp_path, "relay-worker", "loop", *once)
    assert (code, old[0]) == (0, 0), err + old[2]
    missing = ("nosuch", "--script", "script.json", "--month-limit-usd", "1", "--store", "store")
    code, _, err = same(env, tmp_path, "run", "relay-worker run", *missing)
    assert code == 2
    assert "nosuch" in err


def test_follow_commands_answer_as_they_do_under_their_old_names(
    env: dict[str, str], handoff: Path
) -> None:
    for command in (
        ("init", "spec.yaml", "--out", "handoff", "--repo", "repo"),
        ("prepare", "handoff", "--repo", "repo", "--store", "store"),
        ("submit", "handoff", "--store", "store"),
    ):
        code, out, err = done(env, handoff, "relay", *command)
        assert code == 0, f"{command}: {out}{err}"
    run = out.split()[1]
    code, out, err = same(env, handoff, "status", "agentctl status", run, "--store", "store")
    assert code == 0, err
    assert run in out


def test_account_commands_answer_as_they_do_under_their_old_names(
    env: dict[str, str], tmp_path: Path
) -> None:
    code, _, err = same(env, tmp_path, "whoami", "agentctl whoami", "--auth-dir", "auth")
    assert code == 2
    assert "RELAY_CLI_CLIENT_ID" in err


def test_cloud_commands_answer_as_they_do_under_their_old_names(
    env: dict[str, str], tmp_path: Path
) -> None:
    profile = ("--profile", "nosuch")
    code, out, err = same(env, tmp_path, "cloud status", "relay-cloud status", *profile)
    assert code == 1
    assert "nosuch" in out + err


def test_dev_commands_answer_as_they_do_under_their_old_names(
    env: dict[str, str], tmp_path: Path
) -> None:
    code, _, err = same(env, tmp_path, "dev schema export", "relay-schema export", "schemas")
    assert code == 0, err
    assert list((tmp_path / "schemas").glob("*.schema.json"))


@pytest.mark.parametrize(
    ("command", "usage"),
    [
        (["run"], "relay run"),
        (["prove"], "relay prove"),
        (["dev", "simulate"], "relay dev simulate"),
        (["dev", "images", "build", "--bogus"], "relay dev images"),
        (["dev", "lifecycle", "beat", "--bogus"], "relay dev lifecycle"),
    ],
)
def test_usage_and_errors_name_the_relay_command(
    env: dict[str, str], tmp_path: Path, command: list[str], usage: str
) -> None:
    code, _, err = done(env, tmp_path, "relay", *command)
    assert code == 2
    assert err.startswith(f"usage: {usage} ")
    assert f"\n{usage}: error: " in err
    assert not re.search(r"relay-(worker|controller)", err)


IMPORTS = """
import sys
from relay_app.main import app

try:
    app(sys.argv[1:], prog_name="relay")
except SystemExit as stop:
    print("exit", stop.code, file=sys.stderr)
print(*sorted(sys.modules), sep="\\n")
"""


@pytest.mark.parametrize("command", [["--help"], ["status", "nosuch", "--store", "store"]])
def test_help_and_status_import_neither_the_worker_nor_the_cloud_package(
    env: dict[str, str], tmp_path: Path, command: list[str]
) -> None:
    run = subprocess.run(
        [sys.executable, "-c", IMPORTS, *command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "exit " in run.stderr
    loaded = {name.split(".")[0] for name in run.stdout.splitlines()}
    assert "relay_app" in loaded
    assert not loaded & {"relay_worker", "relay_cloud", "relay_gateway", "litellm"}


@pytest.mark.parametrize(
    "name", ["relay", "agentctl", "relay-cloud", "relay-controller", "relay-worker"]
)
def test_each_entry_point_resolves(env: dict[str, str], tmp_path: Path, name: str) -> None:
    (entry,) = entry_points(group="console_scripts", name=name)
    assert callable(entry.load())
    code, out, err = done(env, tmp_path, name, "--help")
    assert code == 0, err
    assert re.match(rf"(?i)\s*usage: {name} ", out), out

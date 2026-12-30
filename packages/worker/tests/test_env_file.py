"""relay-worker takes the provider key from the env file agentctl reads."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from relay_store.local import LocalStore
from relay_worker.main import main
from relay_worker.run import RefusedError

KEY = "RELAY_PROVIDER_API_KEY"


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The key in the environment when the run is about to start, one entry for each start."""
    found: list[str | None] = []

    def stop(*args: object, **kwargs: object) -> str:
        found.append(os.environ.get(KEY))
        return "stopped here"

    def refuse(*args: object, **kwargs: object) -> None:
        stop()
        raise RefusedError("stopped here")

    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setattr("relay_worker.run.check_route", refuse)
    monkeypatch.setattr("relay_worker.run.script_problem", stop)
    monkeypatch.setenv(KEY, "placeholder")
    monkeypatch.delenv(KEY)
    monkeypatch.delenv("RELAY_ENV_FILE")
    return found


@pytest.fixture
def env_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".relay").mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    return home / ".relay" / "env"


@pytest.fixture
def start(store: LocalStore, submit_one: Callable[..., str]) -> Callable[[], int]:
    run_id = submit_one()
    return lambda: main(["run", run_id, "--store", str(store.root), "--month-limit-usd", "5"])


def test_the_key_comes_from_the_home_env_file(
    seen: list[str | None], env_path: Path, start: Callable[[], int]
) -> None:
    env_path.write_text(f"RELAY_API_URL=https://api.example\n{KEY}='from-file'\n")
    env_path.chmod(0o600)
    assert start() == 2
    assert seen == ["from-file"]


def test_a_key_in_the_environment_wins_and_the_file_is_not_read(
    seen: list[str | None],
    env_path: Path,
    start: Callable[[], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_path.write_text("not a settings line\n")
    monkeypatch.setenv(KEY, "from-shell")
    assert start() == 2
    assert seen == ["from-shell"]


def test_relay_env_file_names_another_file(
    seen: list[str | None],
    env_path: Path,
    start: Callable[[], int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = env_path.parent / "other"
    other.write_text(f"{KEY}=from-other\n")
    other.chmod(0o600)
    monkeypatch.setenv("RELAY_ENV_FILE", str(other))
    assert start() == 2
    assert seen == ["from-other"]


def test_a_file_that_does_not_parse_is_named(
    seen: list[str | None],
    env_path: Path,
    start: Callable[[], int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    env_path.write_text("not a settings line\n")
    env_path.chmod(0o600)
    assert start() == 2
    assert f"{env_path}:1: expected KEY=value" in capsys.readouterr().err
    assert seen == []


def test_a_scripted_run_takes_no_key_from_the_file(
    seen: list[str | None],
    env_path: Path,
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    env_path.write_text(f"{KEY}=from-file\n")
    env_path.chmod(0o600)
    script = tmp_path / "script.json"
    script.write_text('{"tasks": {}}')
    argv = ["run", submit_one(), "--store", str(store.root), "--month-limit-usd", "5"]
    assert main([*argv, "--script", str(script)]) == 2
    assert seen == [None]

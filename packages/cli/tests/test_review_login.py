"""The stored login, the settle order and the printed command's paths on the review screen."""

import json
import time
from pathlib import Path
from typing import Any

import pytest
from test_handoff_gates import edit, scope_unproven
from test_review import prepare, reindex
from test_review_destination import (
    BLANK,
    CLIENT,
    EMAIL,
    SETTINGS,
    SUB,
    TOKEN,
    command_of,
    env_file,
    prepared,
    requests,
    runner,
    shell,
    sign_in,
    where,
)

from relay_cli.auth import MemoryStore
from relay_cli.main import app
from relay_cli.tokenstore import FileStore
from repo_fixture import Repo

__all__ = ["env_file", "prepared", "requests"]


def sign_in_of(prepared: Path, **env: str | None) -> dict[str, Any]:
    data = json.loads(shell("review", str(prepared), "--json", **env)[1])
    found: dict[str, Any] = data["where"]["destination"]["sign_in"]
    return found


def test_the_sign_in_object_in_each_case(prepared: Path, tmp_path: Path) -> None:
    logins = tmp_path / "logins"
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    sign_in(logins)
    assert sign_in_of(prepared, **env) == {
        "ready": True,
        "state": "signed_in",
        "missing": [],
        "problems": [],
        "login_needed": False,
    }
    sign_in(logins, expires_at=time.time() - 5, refresh_token="refresh-value")
    assert sign_in_of(prepared, **env) == {
        "ready": True,
        "state": "access_token_expired",
        "missing": [],
        "problems": [],
        "login_needed": False,
    }
    sign_in(logins, expires_at=time.time() - 5)
    assert sign_in_of(prepared, **env) == {
        "ready": False,
        "state": "would_stop",
        "missing": [],
        "problems": ["the login has expired"],
        "login_needed": True,
    }


@pytest.mark.parametrize("expires", ["tomorrow", 10**400, None, True, [1]])
def test_a_stored_login_that_cannot_be_parsed_stops_the_review_without_a_traceback(
    prepared: Path, tmp_path: Path, expires: Any
) -> None:
    logins = tmp_path / "logins"
    stored = {
        "access_token": TOKEN,
        "refresh_token": None,
        "expires_at": expires,
        "email": EMAIL,
        "sub": SUB,
    }
    FileStore(logins).set(CLIENT, json.dumps(stored))
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    done = runner.invoke(app, ["review", str(prepared)], env=BLANK | env)
    assert done.exit_code == 1, done.output
    assert isinstance(done.exception, SystemExit)
    assert "but it would stop: the stored login cannot be read" in where(done.output)
    assert "sign in with" in done.output


def test_a_login_the_store_cannot_read_is_a_reason_to_stop(prepared: Path) -> None:
    class Broken(MemoryStore):
        def get(self, account: str) -> str | None:
            raise OSError("the login directory is not private")

    code, output = shell("review", str(prepared), obj=Broken(), **SETTINGS)
    assert code == 1
    assert "could not read the stored login: the login directory is not private" in where(output)
    assert "sign in with" not in output


def files_of(directory: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*") if p.is_file()
    }


def test_review_leaves_the_login_directory_alone(prepared: Path, tmp_path: Path) -> None:
    missing = tmp_path / "never-made"
    assert shell("review", str(prepared), **(SETTINGS | {"RELAY_AUTH_DIR": str(missing)}))[0] == 1
    assert not missing.exists()
    logins = tmp_path / "logins"
    sign_in(logins, expires_at=time.time() - 5)
    before = files_of(logins)
    assert shell("review", str(prepared), **(SETTINGS | {"RELAY_AUTH_DIR": str(logins)}))[0] == 1
    assert files_of(logins) == before


def test_an_env_file_chosen_by_the_environment_is_named(prepared: Path, env_file: Path) -> None:
    logins = env_file.parent / "logins"
    sign_in(logins)
    code, output = shell(
        "review", str(prepared), "--auth-dir", str(logins), RELAY_ENV_FILE=str(env_file)
    )
    assert code == 0, output
    assert "the submit command needs the same environment: RELAY_ENV_FILE" in where(output)
    assert "--env-file" not in output.split("YOU ARE AGREEING TO")[1]


def test_the_equals_form_of_both_flags_is_carried(
    prepared: Path, tmp_path: Path, env_file: Path
) -> None:
    logins = tmp_path / "logins"
    sign_in(logins)
    code, output = shell(f"--env-file={env_file}", "review", str(prepared), f"--auth-dir={logins}")
    assert code == 0, output
    assert command_of(output) == [
        "--env-file",
        str(env_file),
        "submit",
        str(prepared),
        "--auth-dir",
        str(logins),
    ]


def test_paths_with_a_space_round_trip_through_the_printed_command(
    prepared: Path, tmp_path: Path, requests: list[str]
) -> None:
    directory = tmp_path / "my config"
    directory.mkdir(mode=0o700)
    path = directory / "relay env"
    path.write_text("".join(f"{key}={value}\n" for key, value in SETTINGS.items()))
    path.chmod(0o600)
    logins = tmp_path / "my logins"
    sign_in(logins)
    code, output = shell(
        "--env-file", str(path), "review", str(prepared), "--auth-dir", str(logins)
    )
    assert code == 0, output
    printed = command_of(output)
    assert printed[1] == str(path)
    assert printed[-1] == str(logins)
    requests.clear()  # review's own question
    assert shell(*printed)[0] == 2
    assert requests == [f"Bearer {TOKEN}"]


def test_the_printed_command_signs_in_from_the_directory_it_names(
    prepared: Path, tmp_path: Path, env_file: Path, requests: list[str]
) -> None:
    logins = tmp_path / "logins"
    sign_in(logins)
    printed = command_of(
        shell("--env-file", str(env_file), "review", str(prepared), "--auth-dir", str(logins))[1]
    )
    wrong = [str(tmp_path / "empty") if item == str(logins) else item for item in printed]
    requests.clear()
    code, output = shell(*wrong)
    assert code == 1
    assert "not logged in" in output
    assert requests == []


def test_a_path_with_a_control_character_says_to_type_the_command(
    prepared: Path, tmp_path: Path, env_file: Path
) -> None:
    logins = tmp_path / "logins\x07"
    code, output = shell(
        "--env-file", str(env_file), "review", str(prepared), "--auth-dir", str(logins)
    )
    assert code == 1
    assert "type the command by hand" in output
    assert "\x07" not in output
    plain = shell("--env-file", str(env_file), "review", str(prepared))[1]
    assert "type the command by hand" not in plain


def test_cannot_authenticate_comes_after_every_other_reason_to_settle(
    repo: Repo, prepared: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = SETTINGS | {"RELAY_AUTH_DIR": str(tmp_path / "nobody")}

    def review() -> dict[str, Any]:
        code, output = shell("review", str(prepared), "--json", **env)
        data: dict[str, Any] = json.loads(output)
        assert code == data["exit_code"] == 1
        return data

    data = review()
    assert (data["status"], data["settle"]) == ("cannot_authenticate", ["authenticate"])
    edit(prepared / "run.yaml", 'total_usd: "6.00"', 'total_usd: "27.20"')
    prepare(repo, prepared)
    data = review()
    assert (data["status"], data["settle"]) == (
        "needs_approval",
        ["approve_ceiling", "authenticate"],
    )
    scope_unproven(repo, prepared, tmp_path, capsys)
    data = review()
    assert data["status"] == "needs_approval"
    assert data["settle"] == ["approve_ceiling", "allow_unproven", "authenticate"]


def test_cannot_authenticate_beside_unproven_alone_and_beside_an_open_decision(
    repo: Repo, prepared: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = SETTINGS | {"RELAY_AUTH_DIR": str(tmp_path / "nobody")}
    scope_unproven(repo, prepared, tmp_path, capsys)
    data = json.loads(shell("review", str(prepared), "--json", **env)[1])
    assert (data["status"], data["settle"]) == ("unproven", ["allow_unproven", "authenticate"])
    decision = {"id": "shape", "summary": "Pick an API shape.", "status": "open"}
    (prepared / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    reindex(prepared)
    code, output = shell("review", str(prepared), "--json", **env)
    data = json.loads(output)
    assert code == 1
    assert data["status"] == "blocked"
    assert data["settle"] == ["open_decision", "allow_unproven", "authenticate"]

"""Where the review screen says a submit goes, and whether the command it prints can run."""

import json
import shlex
import time
from pathlib import Path
from typing import Any

import pytest
from test_review import make, prepare, slice_repo
from typer.testing import CliRunner

from relay_cli import remote
from relay_cli.auth import Tokens
from relay_cli.config import ENV_KEYS
from relay_cli.main import app
from relay_cli.tokenstore import FileStore
from repo_fixture import Repo

runner = CliRunner()
CLIENT = "client-for-the-test"
API = "https://api.example.invalid"
SETTINGS = {
    "RELAY_API_URL": API,
    "RELAY_AUTH_URL": "https://login.example.invalid",
    "RELAY_AUTH_ISSUER": "https://issuer.example.invalid",
    "RELAY_CLI_CLIENT_ID": CLIENT,
    "RELAY_AUTH_SCOPES": "openid email",
}
TOKEN, EMAIL, SUB = "token-value-7", "owner-mail@example.invalid", "subject-id-7"
BLANK = dict.fromkeys([*ENV_KEYS, "RELAY_AUTH_DIR", "RELAY_ENV_FILE", "RELAY_STORE"], None)


def shell(*arguments: str, obj: Any = None, **env: str | None) -> tuple[int, str]:
    """One command in a shell whose only RELAY variables are `env`."""
    done = runner.invoke(app, list(arguments), env=BLANK | env, obj=obj)
    return done.exit_code, done.output


def sign_in(directory: Path, **fields: Any) -> None:
    stored: dict[str, Any] = {
        "access_token": TOKEN,
        "refresh_token": None,
        "expires_at": time.time() + 3600,
        "email": EMAIL,
        "sub": SUB,
    } | fields
    FileStore(directory).set(CLIENT, Tokens(**stored).dump())


def command_of(output: str) -> list[str]:
    line = next(line for line in output.splitlines() if " submit " in line and "relay" in line)
    return shlex.split(line)[1:]


def where(output: str) -> str:
    block = output.split("WHAT AND WHERE")[1].split("\nPROOF")[0]
    return " ".join(block.split())


@pytest.fixture
def prepared(repo: Repo, tmp_path: Path) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    return out


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The Authorization header of each request a submit sends; none leaves the machine."""
    sent: list[str] = []

    def send(method: str, url: str, **kwargs: Any) -> Any:
        sent.append(kwargs["headers"]["Authorization"])
        raise ConnectionError("the test stops here")

    monkeypatch.setattr(remote, "send", send)
    return sent


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    directory.mkdir(mode=0o700)
    path = directory / "relay.env"
    path.write_text("".join(f"{key}={value}\n" for key, value in SETTINGS.items()))
    path.chmod(0o600)
    return path


def test_settings_from_the_environment_say_so_and_the_command_needs_them(
    prepared: Path, tmp_path: Path, requests: list[str]
) -> None:
    logins = tmp_path / "logins"
    sign_in(logins)
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    code, output = shell("review", str(prepared), **env)
    assert code == 0, output
    found = where(output)
    assert "goes to the cloud API at api.example.invalid and this shell is signed in" in found
    assert (
        "the submit command needs the same environment: RELAY_AUTH_URL, RELAY_AUTH_ISSUER, "
        "RELAY_CLI_CLIENT_ID, RELAY_AUTH_SCOPES, RELAY_AUTH_DIR"
    ) in found
    assert API in output
    for value in (SETTINGS["RELAY_AUTH_URL"], SETTINGS["RELAY_AUTH_ISSUER"], CLIENT, str(logins)):
        assert value not in output
    printed = command_of(output)
    requests.clear()  # review's own question
    assert shell(*printed, **env)[0] == 2
    assert requests == [f"Bearer {TOKEN}"]


def test_the_printed_command_from_the_environment_fails_without_it(
    prepared: Path, tmp_path: Path
) -> None:
    logins = tmp_path / "logins"
    sign_in(logins)
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    printed = command_of(shell("review", str(prepared), **env)[1])
    code, output = shell(*printed)
    assert code == 2
    assert "RELAY_AUTH_URL is not set" in output


def test_nobody_signed_in_exits_one_and_gives_the_sign_in_command(
    prepared: Path, tmp_path: Path
) -> None:
    env = SETTINGS | {"RELAY_AUTH_DIR": str(tmp_path / "empty")}
    code, output = shell("review", str(prepared), **env)
    assert code == 1
    found = where(output)
    assert "goes to the cloud API at api.example.invalid but it would stop: not logged in" in found
    assert "sign in with: relay login" in found
    data = json.loads(shell("review", str(prepared), "--json", **env)[1])
    assert data["status"] == "cannot_authenticate"
    assert data["exit_code"] == 1
    assert data["settle"] == ["authenticate"]


def test_a_missing_setting_is_named_by_its_variable(prepared: Path, tmp_path: Path) -> None:
    env = {"RELAY_API_URL": API, "RELAY_AUTH_DIR": str(tmp_path / "logins")}
    code, output = shell("review", str(prepared), **env)
    assert code == 1
    found = where(output)
    assert (
        "but it would stop: RELAY_AUTH_URL, RELAY_AUTH_ISSUER, RELAY_CLI_CLIENT_ID not set" in found
    )
    assert "sign in with" not in found
    data = json.loads(shell("review", str(prepared), "--json", **env)[1])
    assert data["status"] == "cannot_authenticate"


def test_an_unusable_setting_says_why(prepared: Path, tmp_path: Path) -> None:
    env = SETTINGS | {"RELAY_AUTH_URL": "http://elsewhere.example.invalid"}
    code, output = shell("review", str(prepared), **env)
    assert code == 1
    assert "RELAY_AUTH_URL must be an https URL" in where(output)


def test_a_missing_setting_does_not_hide_an_unusable_one(prepared: Path, tmp_path: Path) -> None:
    env = SETTINGS | {
        "RELAY_AUTH_URL": "http://elsewhere.example.invalid",
        "RELAY_CLI_CLIENT_ID": None,
        "RELAY_AUTH_DIR": str(tmp_path / "logins"),
    }
    code, output = shell("review", str(prepared), **env)
    assert code == 1
    found = where(output)
    assert "RELAY_CLI_CLIENT_ID not set" in found
    assert "RELAY_AUTH_URL must be an https URL" in found
    sign_in_object = json.loads(shell("review", str(prepared), "--json", **env)[1])["where"][
        "destination"
    ]["sign_in"]
    assert sign_in_object["missing"] == ["RELAY_CLI_CLIENT_ID"]
    assert len(sign_in_object["problems"]) == 1


def test_flags_and_an_env_file_are_carried_as_absolute_paths_and_the_command_runs(
    prepared: Path,
    tmp_path: Path,
    env_file: Path,
    requests: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logins = tmp_path / "logins"
    sign_in(logins)
    monkeypatch.chdir(tmp_path)
    code, output = shell(
        "--env-file", "config/relay.env", "review", str(prepared), "--auth-dir", "logins"
    )
    assert code == 0, output
    assert "goes to the cloud API at api.example.invalid and this shell is signed in" in where(
        output
    )
    assert "needs the same environment" not in output
    printed = command_of(output)
    requests.clear()
    assert printed == [
        "--env-file",
        str(env_file),
        "submit",
        str(prepared),
        "--auth-dir",
        str(logins),
    ]
    assert shell(*printed)[0] == 2
    assert requests == [f"Bearer {TOKEN}"]


def test_flags_and_an_api_url_flag_are_all_carried(
    prepared: Path, tmp_path: Path, env_file: Path
) -> None:
    logins = tmp_path / "logins"
    code, output = shell(
        "--env-file",
        str(env_file),
        "review",
        str(prepared),
        "--auth-dir",
        str(logins),
        "--api-url",
        API + "/v1",
    )
    assert code == 1
    printed = command_of(output)
    assert printed[:2] == ["--env-file", str(env_file)]
    assert printed[2:4] == ["submit", str(prepared)]
    assert printed[4:] == ["--api-url", API + "/v1", "--auth-dir", str(logins)]
    found = where(output)
    login = f"relay --env-file {env_file} login --auth-dir {logins}"
    assert f"sign in with: {login}" in found


def test_a_stored_login_is_not_printed_or_logged(prepared: Path, tmp_path: Path) -> None:
    logins = tmp_path / "logins"
    sign_in(logins)
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    code, output = shell("review", str(prepared), **env)
    shown = shell("review", str(prepared), "--json", **env)[1]
    assert code == 0
    for secret in (TOKEN, EMAIL, SUB):
        assert secret not in output
        assert secret not in shown


def test_an_expired_login_with_a_refresh_token_counts_as_signed_in(
    prepared: Path, tmp_path: Path
) -> None:
    logins = tmp_path / "logins"
    sign_in(logins, expires_at=time.time() - 5, refresh_token="refresh-value")
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    code, output = shell("review", str(prepared), **env)
    assert code == 0, output
    assert (
        "and this shell has a login whose access token has expired; submit will refresh it, "
        "which review cannot check"
    ) in where(output)
    assert "and this shell is signed in" not in output
    assert "sign in with" not in output


def test_an_expired_login_without_one_does_not_count(prepared: Path, tmp_path: Path) -> None:
    logins = tmp_path / "logins"
    sign_in(logins, expires_at=time.time() - 5)
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    code, output = shell("review", str(prepared), **env)
    assert code == 1
    assert "but it would stop: the login has expired" in where(output)
    assert FileStore(logins).get(CLIENT) is not None


def test_a_local_store_needs_no_sign_in(prepared: Path, tmp_path: Path) -> None:
    store = tmp_path / "chosen"
    env = SETTINGS | {"RELAY_AUTH_DIR": str(tmp_path / "empty")}
    code, output = shell("review", str(prepared), "--store", str(store), **env)
    assert code == 0, output
    assert f"a submit from this shell goes to the local store at {store}" in where(output)
    assert "signed in" not in output
    assert command_of(output) == ["submit", str(prepared), "--store", str(store)]
    data = json.loads(shell("review", str(prepared), "--store", str(store), "--json")[1])
    assert data["status"] == "ready"
    assert "sign_in" not in data["where"]["destination"]

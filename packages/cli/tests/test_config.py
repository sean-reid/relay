import os
import re
import time
from pathlib import Path

import pytest
from idp_fixture import CLIENT_ID, EMAIL, FakeIdp
from test_login import Browser, runner

from relay_cli.auth import MemoryStore, Tokens
from relay_cli.config import CliConfig, EnvFileError, load
from relay_cli.main import app

KEYS = (
    "RELAY_API_URL",
    "RELAY_AUTH_URL",
    "RELAY_AUTH_ISSUER",
    "RELAY_CLI_CLIENT_ID",
    "RELAY_AUTH_SCOPES",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)


def write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def test_file_values_load_into_the_config(tmp_path: Path) -> None:
    path = write(
        tmp_path / "env",
        "# from tofu output\n"
        "\n"
        "RELAY_API_URL=https://api.example.test\n"
        "RELAY_AUTH_URL = https://auth.example.test\n"
        'RELAY_AUTH_ISSUER="https://issuer.example.test/pool"\n'
        "RELAY_CLI_CLIENT_ID='client-1'\n"
        "RELAY_AUTH_SCOPES=openid email relay-api/runs:read\n",
    )
    assert load(path, {}) == CliConfig(
        api_url="https://api.example.test",
        auth_url="https://auth.example.test",
        issuer="https://issuer.example.test/pool",
        client_id="client-1",
        scopes="openid email relay-api/runs:read",
    )


def test_a_missing_file_gives_an_empty_config(tmp_path: Path) -> None:
    assert load(tmp_path / "absent" / "env", {}) == CliConfig()
    assert load(tmp_path / "env", {}) == CliConfig()


def test_environment_beats_the_file(tmp_path: Path) -> None:
    path = write(
        tmp_path / "env", "RELAY_AUTH_URL=https://file.test\nRELAY_API_URL=https://a.test\n"
    )
    config = load(path, {"RELAY_AUTH_URL": "https://env.test", "RELAY_CLI_CLIENT_ID": "from-env"})
    assert config.auth_url == "https://env.test"
    assert config.client_id == "from-env"
    assert config.api_url == "https://a.test"


def test_an_empty_environment_value_does_not_hide_the_file(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "RELAY_AUTH_URL=https://file.test\n")
    assert load(path, {"RELAY_AUTH_URL": ""}).auth_url == "https://file.test"


def test_a_quoted_value_keeps_inner_spaces_and_the_other_quote(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "RELAY_AUTH_SCOPES=\" a 'b' \"\n")
    assert load(path, {}).scopes == " a 'b' "


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("SOMETHING_ELSE=x", "env:1: 'SOMETHING_ELSE' is not a setting agentctl reads"),
        ("export RELAY_AUTH_URL=x", "env:1: 'export RELAY_AUTH_URL' is not a setting"),
        ("RELAY_AUTH_URL", "env:1: expected KEY=value"),
        ("=value", "env:1: expected KEY=value"),
        ("RELAY_AUTH_URL='unclosed", "env:1: unbalanced quote"),
        ("RELAY_AUTH_URL=\"mismatch'", "env:1: unbalanced quote"),
        ("RELAY_AUTH_URL='", "env:1: unbalanced quote"),
    ],
)
def test_bad_lines_name_the_file_and_line(tmp_path: Path, line: str, expected: str) -> None:
    path = write(tmp_path / "env", line + "\n")
    with pytest.raises(EnvFileError) as caught:
        load(path, {})
    assert expected in str(caught.value)
    assert str(path) in str(caught.value)


def test_the_line_number_counts_comments_and_blanks(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "# one\n\nRELAY_AUTH_URL=x\nbogus\n")
    with pytest.raises(EnvFileError, match=r"env:4: expected KEY=value"):
        load(path, {})


def test_errors_never_echo_a_value(tmp_path: Path) -> None:
    secret = "hunter2-do-not-print"
    for text in (f"{secret}\n", f"RELAY_AUTH_URL='{secret}\n", f"OTHER={secret}\n"):
        path = write(tmp_path / "env", text)
        with pytest.raises(EnvFileError) as caught:
            load(path, {})
        assert secret not in str(caught.value)


def test_a_repeated_key_is_an_error(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "RELAY_AUTH_URL=a\nRELAY_AUTH_URL=b\n")
    with pytest.raises(EnvFileError, match=r"env:2: RELAY_AUTH_URL is set twice"):
        load(path, {})


def test_a_symlinked_directory_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    write(real / "env", "RELAY_AUTH_URL=https://file.test\n")
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(EnvFileError, match="cannot use"):
        load(link / "env", {})


def test_a_symlinked_file_is_refused(tmp_path: Path) -> None:
    target = write(tmp_path / "elsewhere", "RELAY_AUTH_URL=https://file.test\n")
    (tmp_path / "dir").mkdir()
    (tmp_path / "dir" / "env").symlink_to(target)
    with pytest.raises(EnvFileError, match="cannot read"):
        load(tmp_path / "dir" / "env", {})


def test_a_file_writable_by_others_is_refused(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "RELAY_AUTH_URL=x\n", mode=0o666)
    with pytest.raises(EnvFileError, match="writable by others"):
        load(path, {})


def test_a_group_writable_directory_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "loose"
    path = write(directory / "env", "RELAY_AUTH_URL=x\n")
    directory.chmod(0o777)
    with pytest.raises(EnvFileError, match="writable by others"):
        load(path, {})


def test_a_world_readable_file_is_accepted(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "RELAY_AUTH_URL=https://file.test\n", mode=0o644)
    assert load(path, {}).auth_url == "https://file.test"


def test_a_directory_in_place_of_the_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "env").mkdir()
    with pytest.raises(EnvFileError, match="regular file"):
        load(tmp_path / "env", {})


def test_a_file_that_is_not_text_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "env"
    path.write_bytes(b"\xff\xfe\x00")
    path.chmod(0o600)
    with pytest.raises(EnvFileError, match="not UTF-8"):
        load(path, {})


def test_login_takes_every_setting_from_the_file_alone(idp: FakeIdp, env_file: Path) -> None:
    write(
        env_file,
        f"RELAY_API_URL=https://api.example.test\n"
        f"RELAY_AUTH_URL={idp.url}\n"
        f"RELAY_AUTH_ISSUER={idp.issuer}\n"
        f"RELAY_CLI_CLIENT_ID={CLIENT_ID}\n"
        f"RELAY_AUTH_SCOPES=openid email local-api/runs:read\n",
    )
    store = MemoryStore()
    with Browser():
        result = runner.invoke(app, ["login", "--port", "0", "--no-browser"], obj=store)
    assert result.exit_code == 0, result.output
    assert idp.authorize_queries[0]["scope"] == "openid email local-api/runs:read"
    assert idp.authorize_queries[0]["client_id"] == CLIENT_ID
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.email == EMAIL


def test_login_without_scopes_in_the_file_uses_the_defaults(idp: FakeIdp, env_file: Path) -> None:
    write(
        env_file,
        f"RELAY_AUTH_URL={idp.url}\nRELAY_AUTH_ISSUER={idp.issuer}\nRELAY_CLI_CLIENT_ID={CLIENT_ID}\n",
    )
    with Browser():
        result = runner.invoke(app, ["login", "--port", "0", "--no-browser"], obj=MemoryStore())
    assert result.exit_code == 0, result.output
    assert (
        idp.authorize_queries[0]["scope"] == "openid email relay-api/runs:read relay-api/runs:write"
    )


def test_environment_and_flags_beat_the_file_in_login(idp: FakeIdp, env_file: Path) -> None:
    write(
        env_file,
        f"RELAY_AUTH_URL={idp.url}\nRELAY_AUTH_ISSUER={idp.issuer}\n"
        f"RELAY_CLI_CLIENT_ID=from-file\nRELAY_AUTH_SCOPES=openid email file/scope\n",
    )
    env = {"RELAY_CLI_CLIENT_ID": CLIENT_ID, "RELAY_AUTH_SCOPES": "openid email env/scope"}
    with Browser():
        result = runner.invoke(
            app, ["login", "--port", "0", "--no-browser"], obj=MemoryStore(), env=env
        )
    assert result.exit_code == 0, result.output
    assert idp.authorize_queries[0]["client_id"] == CLIENT_ID
    assert idp.authorize_queries[0]["scope"] == "openid email env/scope"

    with Browser():
        result = runner.invoke(
            app,
            ["login", "--port", "0", "--no-browser", "--scopes", "openid email flag/scope"],
            obj=MemoryStore(),
            env=env,
        )
    assert result.exit_code == 0, result.output
    assert idp.authorize_queries[1]["scope"] == "openid email flag/scope"


def test_whoami_and_logout_read_the_client_id_from_the_file(env_file: Path) -> None:
    write(env_file, f"RELAY_CLI_CLIENT_ID={CLIENT_ID}\n")
    store = MemoryStore()
    assert runner.invoke(app, ["whoami"], obj=store).output.strip() == (
        "no one is logged in; run agentctl login"
    )
    result = runner.invoke(app, ["logout"], obj=store)
    assert result.exit_code == 0, result.output


def test_a_bad_file_stops_whoami_with_the_line(env_file: Path) -> None:
    write(env_file, "RELAY_AUTH_URL=x\nnope\n")
    result = runner.invoke(app, ["whoami"], obj=MemoryStore())
    assert result.exit_code == 2
    assert f"{env_file}:2: expected KEY=value" in result.output


def test_a_bad_file_does_not_touch_commands_that_ignore_it(env_file: Path, tmp_path: Path) -> None:
    write(env_file, "nope\n")
    result = runner.invoke(app, ["prepare", str(tmp_path)])
    assert result.exit_code == 2
    assert "has no run.yaml" in result.output
    assert "expected KEY=value" not in result.output
    result = runner.invoke(app, ["login", "--help"])
    assert result.exit_code == 0
    assert "--auth-url" in re.sub(r"\x1b\[[0-9;]*m", "", result.output)


def test_environment_beats_the_file_for_whoami_and_logout(env_file: Path) -> None:
    write(env_file, "RELAY_CLI_CLIENT_ID=from-file\n")
    store = MemoryStore()
    store.set("from-env", Tokens("tok", None, time.time() + 3600, "a@example.test", "sub").dump())
    env = {"RELAY_CLI_CLIENT_ID": "from-env"}
    result = runner.invoke(app, ["whoami"], obj=store, env=env)
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "a@example.test"
    assert runner.invoke(app, ["logout"], obj=store, env=env).exit_code == 0
    assert store.get("from-env") is None


def test_a_url_with_credentials_never_reaches_the_output(env_file: Path) -> None:
    write(env_file, "RELAY_AUTH_URL=https://user:secret@host\nRELAY_CLI_CLIENT_ID=c\n")
    result = runner.invoke(app, ["login", "--issuer", "https://i.example.test", "--no-browser"])
    assert result.exit_code == 2
    assert "RELAY_AUTH_URL" in result.output
    assert "secret" not in result.output


def test_a_long_unknown_key_is_cut_short(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "K" * 200 + "=x\n")
    with pytest.raises(EnvFileError) as caught:
        load(path, {})
    assert "K" * 41 not in str(caught.value)


def test_a_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    path = tmp_path / "env"
    os.mkfifo(path, 0o600)
    started = time.monotonic()
    with pytest.raises(EnvFileError, match="regular file"):
        load(path, {})
    assert time.monotonic() - started < 2


def test_env_file_override_variable_points_at_another_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = write(tmp_path / "other" / "env", f"RELAY_CLI_CLIENT_ID={CLIENT_ID}\n")
    monkeypatch.setenv("RELAY_ENV_FILE", str(other))
    result = runner.invoke(app, ["whoami"], obj=MemoryStore())
    assert "no one is logged in" in result.output


def test_the_workers_key_is_not_a_bad_line(tmp_path: Path) -> None:
    path = write(
        tmp_path / "env",
        "RELAY_API_URL=https://a.test\nRELAY_PROVIDER_API_KEY=placeholder\n",
    )
    assert load(path, {}) == CliConfig(api_url="https://a.test")


def test_a_file_that_holds_the_key_must_be_private(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "RELAY_PROVIDER_API_KEY=placeholder\n", 0o644)
    with pytest.raises(EnvFileError) as caught:
        load(path, {})
    assert str(caught.value) == (
        f"{path} holds RELAY_PROVIDER_API_KEY and others can read it; run: chmod 600 {path}"
    )


def test_a_file_without_the_key_may_be_read_by_others(tmp_path: Path) -> None:
    path = write(tmp_path / "env", "RELAY_API_URL=https://a.test\n", 0o644)
    assert load(path, {}).api_url == "https://a.test"

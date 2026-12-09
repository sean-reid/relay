"""The lines that end `up` and `finish`, for each state of this computer's sign-in."""

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from relay_cli.auth import Tokens
from relay_cli.tokenstore import FileStore
from relay_cloud import next_steps

URL = "https://auth.example.com"
ISSUER = "https://cognito-idp.us-west-2.amazonaws.com/us-west-2_pool"
LOGIN_LINE = (
    "Run `uv run agentctl login` in this folder so this computer can submit work. "
    "It opens your browser."
)


def settings(client: str) -> str:
    return (
        "RELAY_API_URL=https://api.example.com\n"
        f"RELAY_AUTH_URL={URL}\n"
        f"RELAY_AUTH_ISSUER={ISSUER}\n"
        f"RELAY_CLI_CLIENT_ID={client}\n"
    )


def outputs(client: str = "this-client") -> dict[str, Any]:
    return {"cli_env": {"value": settings(client)}}


def run_in(base: Path, **environ: str) -> Any:
    return SimpleNamespace(base=base, environ=environ, env_tag="acct-region-relay")


def sign_in(directory: Path, client: str, *, expires: float, refresh: str | None = None) -> None:
    FileStore(directory).set(
        client, Tokens("access", refresh, expires, "owner@example.com", "sub").dump()
    )


def said(capsys: pytest.CaptureFixture[str], base: Path, *, new_login: bool) -> list[str]:
    next_steps.say_next(run_in(base), outputs(), new_login=new_login)
    return [line for line in capsys.readouterr().out.splitlines() if line]


def test_a_first_run_on_a_computer_that_is_not_signed_in_says_all_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert said(capsys, tmp_path, new_login=True) == [
        "First, sign in at the dashboard and set your password.",
        "Then run `uv run agentctl login` in this folder so this computer can submit work. "
        "It opens your browser.",
        "Then run /handoff in a project.",
    ]


def test_a_first_run_on_a_computer_already_signed_in_leaves_the_login_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sign_in(tmp_path / "auth", "this-client", expires=time.time() + 3600)
    assert said(capsys, tmp_path, new_login=True) == [
        "First, sign in at the dashboard and set your password.",
        "Then run /handoff in a project.",
    ]


def test_a_second_run_on_a_signed_in_computer_says_nothing_more(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sign_in(tmp_path / "auth", "this-client", expires=time.time() + 3600)
    assert said(capsys, tmp_path, new_login=False) == []


def test_a_login_that_can_be_refreshed_counts_as_signed_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sign_in(tmp_path / "auth", "this-client", expires=time.time() - 10, refresh="refresh")
    assert said(capsys, tmp_path, new_login=False) == []


def test_a_second_run_on_a_computer_not_signed_in_says_only_the_login(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert said(capsys, tmp_path, new_login=False) == [LOGIN_LINE]


def test_a_login_that_has_expired_with_nothing_to_refresh_it_is_not_signed_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sign_in(tmp_path / "auth", "this-client", expires=time.time() - 10)
    assert said(capsys, tmp_path, new_login=False) == [LOGIN_LINE]


def test_a_login_for_another_install_does_not_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sign_in(tmp_path / "auth", "another-client", expires=time.time() + 3600)
    assert said(capsys, tmp_path, new_login=False) == [LOGIN_LINE]


def test_the_directory_the_environment_names_is_the_one_that_is_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    elsewhere = tmp_path / "elsewhere"
    sign_in(elsewhere, "this-client", expires=time.time() + 3600)
    run = run_in(tmp_path / "base", RELAY_AUTH_DIR=str(elsewhere))
    next_steps.say_next(run, outputs(), new_login=False)
    assert capsys.readouterr().out == ""


def test_settings_written_beside_an_existing_env_file_are_named_in_the_login_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "env").write_text(settings("other-install"))
    assert said(capsys, tmp_path, new_login=False) == [
        "After the cp above, run `uv run agentctl login` in this folder so this computer can "
        "submit work. It opens your browser."
    ]


def test_a_login_file_that_cannot_be_read_counts_as_not_signed_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    FileStore(tmp_path / "auth").set("this-client", "[" * 60000)
    assert said(capsys, tmp_path, new_login=False) == [LOGIN_LINE]


def test_outputs_without_the_settings_still_end_with_the_login_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for given in ({}, {"cli_env": {"value": None}}):
        next_steps.say_next(run_in(tmp_path), given, new_login=False)
        assert LOGIN_LINE in capsys.readouterr().out

"""The command as typer reads it: every flag reaches the option it names, and the defaults are
the ones `up` has."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cloud import main
from relay_cloud.module_step import ModuleOptions

FLAGS = [
    "module",
    "--profile",
    "work",
    "--region",
    "eu-west-1",
    "--email",
    "owner@example.com",
    "--name-prefix",
    "mine",
    "--month-limit-usd",
    "7.50",
    "--provider-key-env",
    "KEY_VARIABLE",
    "--replace-provider-key",
    "--out",
    "block.tf",
]


def spy(monkeypatch: pytest.MonkeyPatch) -> list[ModuleOptions]:
    seen: list[ModuleOptions] = []

    def run(options: ModuleOptions, stand_in: object = None) -> int:
        seen.append(options)
        return 0

    monkeypatch.setattr(main, "run_module", run)
    return seen


def test_every_flag_reaches_the_option_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = spy(monkeypatch)
    done = CliRunner().invoke(main.app, FLAGS)
    assert done.exit_code == 0, done.output
    assert seen == [
        ModuleOptions(
            profile="work",
            region="eu-west-1",
            email="owner@example.com",
            name_prefix="mine",
            month_limit_usd="7.50",
            provider_key_env="KEY_VARIABLE",
            replace_provider_key=True,
            out=Path("block.tf"),
        )
    ]


def test_without_flags_the_defaults_are_up_s_and_nothing_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = spy(monkeypatch)
    assert CliRunner().invoke(main.app, ["module"]).exit_code == 0
    assert seen == [ModuleOptions()]
    assert seen[0].name_prefix == "relay"
    assert seen[0].out is None


def test_a_flag_the_command_does_not_have_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    spy(monkeypatch)
    done = CliRunner().invoke(main.app, ["module", "--github-app", "new"])
    assert done.exit_code == 2


def test_the_exit_code_of_the_run_is_the_exit_code_of_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "run_module", lambda options, stand_in=None: 3)
    assert CliRunner().invoke(main.app, ["module"]).exit_code == 3

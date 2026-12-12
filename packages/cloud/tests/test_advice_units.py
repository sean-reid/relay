"""The advice repositories list: what the flags make of it and which names are refused."""

import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from relay_cloud import advice, main
from relay_cloud.errors import CloudError
from relay_cloud.run import platform_values


def flags(*values: str, clear: bool = False) -> advice.Given:
    return advice.given(list(values) or None, clear)


def test_repeated_and_comma_separated_names_are_added_once_to_what_is_stored() -> None:
    given = flags("a/one,b/two", "A/ONE", " c/three ")
    assert advice.settle(given, ["b/two"]) == ["b/two", "a/one", "c/three"]


def test_case_differing_names_match_the_stored_one() -> None:
    assert advice.settle(flags("A/ONE", "a/one"), ["a/one"]) == ["a/one"]


@pytest.mark.parametrize("name", ["a_b/c.d-e", "A/b", "0/1", "x.y/_z", "-/."])
def test_names_with_the_allowed_characters_are_accepted(name: str) -> None:
    advice.validate(flags(name))


def test_the_name_pattern_is_the_one_the_infrastructure_checks() -> None:
    text = (Path(__file__).parents[3] / "infra" / "relay" / "variables.tf").read_text()
    found = re.search(r'can\(regex\("(\^[^"]+\$)", name\)\)', text)
    assert found is not None
    assert found.group(1) == f"^{advice.NAME.pattern}$"


def test_no_flag_keeps_the_stored_list() -> None:
    assert advice.settle(flags(), ["a/one"]) == ["a/one"]


def test_clear_empties_the_list_before_the_names_are_added() -> None:
    assert advice.settle(flags(clear=True), ["a/one"]) == []
    assert advice.settle(flags("b/two", clear=True), ["a/one"]) == ["b/two"]


@pytest.mark.parametrize("name", ["one", "a/", "/b", "a/b/c", "a b/c", "a/b;c", "https://x/y"])
def test_a_name_that_is_not_owner_slash_name_is_refused(name: str) -> None:
    with pytest.raises(CloudError, match="is not owner/name"):
        advice.validate(flags(name))


def test_the_list_reaches_the_platform_variable_only_when_it_is_not_empty() -> None:
    base: dict[str, Any] = {
        "region": "us-west-2",
        "prefix": "relay",
        "email": "o@example.com",
        "principal_arn": "arn",
        "month_limit": "5",
        "worker": None,
        "artifact": {},
        "broker": None,
    }
    assert "routing_repositories" not in platform_values(**base)
    named = platform_values(**base, advice_repositories=("a/one", "b/two"))
    assert named["routing_repositories"] == ["a/one", "b/two"]


@pytest.mark.parametrize("command", ["up", "update"])
def test_the_real_command_parses_repeated_names_and_the_clear_flag(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def take(options: Any) -> int:
        seen.append(options)
        return 0

    monkeypatch.setattr(main, "run_command", take)
    monkeypatch.setattr(main, "run_update", take)
    flags = ["--advice-repository", "a/one", "--advice-repository", "b/two,c/three"]
    done = CliRunner().invoke(main.app, [command, *flags, "--clear-advice-repositories"])
    assert done.exit_code == 0, done.output
    (options,) = seen
    assert options.advice_given == advice.Given(("a/one", "b/two", "c/three"), True)

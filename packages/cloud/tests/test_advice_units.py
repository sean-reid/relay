"""The advice repositories list: what the flags make of it and which names are refused."""

import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from relay_cloud import advice, main, settings, states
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


BASE: dict[str, Any] = {
    "region": "us-west-2",
    "prefix": "relay",
    "email": "o@example.com",
    "principal_arn": "arn",
    "month_limit": "5",
    "worker": None,
    "artifact": {},
    "broker": None,
}


def test_no_flag_keeps_the_scope_and_an_unset_one_adds_no_platform_variable() -> None:
    kept = advice.Scope(True, ("a/one",), 7)
    assert advice.settle_scope(flags(), kept) == kept
    assert advice.settle_scope(flags(), advice.UNSET) == advice.UNSET
    assert platform_values(**BASE) == platform_values(**BASE, advice_scope=advice.UNSET)
    assert not any(name.startswith("routing") for name in platform_values(**BASE))


def test_the_flags_change_the_scope_and_reach_the_platform_variables() -> None:
    given = advice.given(None, False, True, ["a/one,b/two", "A/ONE"], False, "9")
    scope = advice.settle_scope(given, advice.Scope(excluded=("b/two",)))
    assert scope == advice.Scope(True, ("b/two", "a/one"), 9)
    values = platform_values(**BASE, advice_scope=scope)
    assert values["routing_all_repositories"] is True
    assert values["routing_excluded_repositories"] == ["b/two", "a/one"]
    assert values["routing_daily_limit"] == 9
    off = advice.given(None, False, False, None, True)
    assert advice.settle_scope(off, scope) == advice.Scope(daily_limit=9)


def test_clearing_the_listed_repositories_keeps_the_opt_outs() -> None:
    scope = advice.Scope(True, ("a/one",))
    assert advice.settle_scope(flags(clear=True), scope) == scope


@pytest.mark.parametrize(
    ("given", "said"),
    [
        (advice.given(None, False, excluded=["nope"]), "--no-advice-repository 'nope'"),
        (advice.given(None, False, daily_limit="-1"), "--advice-daily-limit '-1'"),
        (advice.given(None, False, daily_limit="1.5"), "--advice-daily-limit '1.5'"),
    ],
)
def test_a_bad_opt_out_or_limit_is_refused(given: advice.Given, said: str) -> None:
    with pytest.raises(CloudError, match=re.escape(said)):
        advice.validate(given)


def test_the_screen_says_it_in_plain_words_and_nothing_for_an_unset_install() -> None:
    assert advice.lines(advice.UNSET, advice.UNSET) == []
    assert advice.changes(advice.UNSET, advice.UNSET) == []
    everyone = advice.Scope(True, ("a/one",))
    assert advice.lines(everyone, advice.UNSET) == [
        "Advice is recorded for every repository, except a/one."
    ]
    assert advice.lines(advice.Scope(True), advice.Scope(True)) == [
        "Advice is recorded for every repository."
    ]
    assert advice.lines(advice.UNSET, advice.Scope(True)) == [
        "Advice is recorded only for the listed repositories."
    ]


class Bucket:
    def __init__(self) -> None:
        self.body = b""

    def put_object(self, **request: Any) -> None:
        self.body = request["Body"]

    def get_object(self, **_: Any) -> dict[str, Any]:
        return {"Body": io.BytesIO(self.body)}


def test_the_stored_answers_remember_the_scope_and_hold_no_new_key_without_one() -> None:
    s3 = Bucket()
    plain = settings.Settings("1", "us-west-2", "relay", "o@example.com", "5")
    settings.write(s3, "b", plain)
    unset = {"advice_all_repositories", "advice_excluded", "advice_daily_limit"}
    assert not unset & set(json.loads(s3.body))
    assert settings.read(s3, "b", "1") == plain
    scope = advice.Scope(True, ("a/one",), 9)
    settings.write(s3, "b", plain.with_scope(scope))
    found = settings.read(s3, "b", "1")
    assert found is not None
    assert found.advice_scope == scope


def test_the_state_says_which_scope_is_deployed() -> None:
    def state(variables: dict[str, str]) -> str:
        function = {
            "type": "aws_lambda_function",
            "name": "api",
            "instances": [{"attributes": {"environment": [{"variables": variables}]}}],
        }
        return json.dumps({"resources": [{"mode": "managed", **function}]})

    stored_scope = advice.Scope(True, ("a/one",), 9)
    assert states.deployed_scope(None, stored_scope) == stored_scope
    assert states.deployed_scope(state({}), stored_scope) == advice.UNSET
    deployed = {
        "RELAY_ROUTING_ALL_REPOSITORIES": "1",
        "RELAY_ROUTING_EXCLUDED_REPOSITORIES": "a/one",
        "RELAY_ROUTING_DAILY_LIMIT": "9",
    }
    assert states.deployed_scope(state(deployed), advice.UNSET) == stored_scope


@pytest.mark.parametrize("command", ["up", "update"])
def test_the_real_command_parses_the_scope_flags(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def take(options: Any) -> int:
        seen.append(options)
        return 0

    monkeypatch.setattr(main, "run_command", take)
    monkeypatch.setattr(main, "run_update", take)
    on = [
        "--advice-all-repositories",
        "--no-advice-repository",
        "a/one",
        "--clear-no-advice-repositories",
        "--advice-daily-limit",
        "9",
    ]
    for arguments in (on, ["--no-advice-all-repositories"], []):
        done = CliRunner().invoke(main.app, [command, *arguments])
        assert done.exit_code == 0, done.output
    first, off, neither = (options.advice_given for options in seen)
    assert first == advice.Given((), False, True, ("a/one",), True, "9")
    assert off.all_repositories is False
    assert neither.all_repositories is None
    assert not neither.any

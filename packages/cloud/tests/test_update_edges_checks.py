"""A check that cannot be asked, and `up` run against an API that runs another commit. The other
cases are in test_update_edges.py."""

from pathlib import Path

import pytest
from update_support import (
    API,
    TOKEN,
    UP_ARGS,
    Installed,
    first_api_zip,
    live,
    put_api_package,
    update,
)

from stand_in_world import run_with_yes

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="session")
def first_api(older: Installed, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return first_api_zip(older.root, tmp_path_factory)


@pytest.fixture
def installed(older: Installed) -> Installed:
    older.restore()
    return older


def test_a_check_that_could_not_be_asked_puts_the_function_back_after_a_move(
    installed: Installed,
) -> None:
    moto = installed.moto
    moto.deny("lambda:Invoke")
    moved = update(installed)
    text = moved.output.replace("\r", "")
    assert moved.code == 1, text[-3000:]
    assert "it could not be checked" in text
    assert f"I moved its live alias back to version {installed.old[TOKEN]}." in text
    assert live(moto)[TOKEN]["version"] == installed.old[TOKEN]
    assert "FAILING" not in text


def test_up_does_not_say_nothing_to_change_when_the_api_runs_another_commit(
    installed: Installed, first_api: Path
) -> None:
    moto = installed.moto
    assert update(installed).code == 0
    before = live(moto)[API]["version"]
    put_api_package(moto, first_api)
    mark = len(moto.writes())
    done = run_with_yes(installed.sandbox, UP_ARGS)
    assert done.code == 1, done.output[-3000:]
    assert "Nothing to change" not in done.output
    assert "API runs another commit than" in done.output
    assert "Run `uv run relay-cloud update` to bring every part to it." in done.output
    assert moto.writes()[mark:] == []
    moto.client("lambda").update_alias(FunctionName=API, Name="live", FunctionVersion=before)
    again = run_with_yes(installed.sandbox, UP_ARGS)
    assert again.code == 0, again.output[-3000:]
    assert "Nothing to change" in again.output

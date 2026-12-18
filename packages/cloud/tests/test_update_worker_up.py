"""`update` with the worker machine running: its release is set first, nothing else moves while
it drains, the command waits for it to stop, and then the rest goes as it does for a stopped one."""

import pytest
from older_commit import clone_at, git
from stand_in_state import Standard
from update_support import (
    ARGS,
    RELEASE,
    Installed,
    current_of,
    drift,
    machine_id,
    refused,
    release_parameter,
    update,
)

from stand_in_world import Terminal

pytestmark = pytest.mark.tofu

MOVES = ("lambda:UpdateAlias", "lambda:UpdateFunctionCode", "lambda:PublishVersion")


@pytest.fixture
def installed(restored: Standard, monkeypatch: pytest.MonkeyPatch) -> Installed:
    found = current_of(restored)
    monkeypatch.setitem(found.sandbox.env, "RELAY_TEST_DRAIN_POLL", "1")
    return found


def behind(i: Installed) -> str:
    """The worker is set to run the commit before this one, and a setting has drifted, so the
    update has code to move; the worker machine is running."""
    earlier = git(i.root, "rev-parse", "HEAD~1")
    i.moto.client("ssm").put_parameter(Name=RELEASE, Value=earlier, Type="String", Overwrite=True)
    drift(i.moto)
    i.moto.client("ec2").start_instances(InstanceIds=[machine_id(i.moto)])
    return earlier


def actions(i: Installed, mark: int) -> list[str]:
    return [call["action"] for call in i.moto.writes()[mark:]]


def test_the_release_is_set_first_nothing_moves_while_it_drains_and_the_api_moves_after_it_stops(
    installed: Installed,
) -> None:
    behind(installed)
    mark = len(installed.moto.writes())
    terminal = Terminal(installed.sandbox, list(ARGS), None, command="update")
    terminal.wait_for("Type yes to go ahead")
    assert "the worker machine" in terminal.output.lower()
    terminal.send("yes")
    terminal.wait_for("Waiting for the worker machine to stop")
    assert release_parameter(installed.moto) == installed.head
    assert actions(installed, mark) == ["ssm:PutParameter"]
    installed.moto.client("ec2").stop_instances(InstanceIds=[machine_id(installed.moto)])
    terminal.wait_for("I read the install again and carry on")
    while terminal.output.count("Type yes to go ahead") < 2:
        terminal.drain(0.5)
    terminal.send("yes")
    done = terminal.finish()
    assert done.code == 0, done.output[-3000:]
    later = actions(installed, mark)
    assert later[0] == "ssm:PutParameter"
    assert any(a in later for a in MOVES) or "lambda:UpdateFunctionConfiguration" in later
    assert release_parameter(installed.moto) == installed.head
    assert "ec2:StartInstances" not in later


def test_an_interrupted_wait_is_picked_up_by_the_next_run_without_setting_the_release_again(
    installed: Installed,
) -> None:
    behind(installed)
    first = update(installed, stop="drain")
    assert first.code == 3, first.output[-3000:]
    assert release_parameter(installed.moto) == installed.head
    installed.moto.client("ec2").stop_instances(InstanceIds=[machine_id(installed.moto)])
    mark = len(installed.moto.writes())
    again = update(installed)
    assert again.code == 0, again.output[-3000:]
    assert "ssm:PutParameter" not in actions(installed, mark)
    assert "Waiting for the worker machine" not in again.output


def test_a_worker_that_does_not_stop_in_time_leaves_its_release_set_and_says_how_to_resume(
    installed: Installed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(installed.sandbox.env, "RELAY_TEST_DRAIN_WAIT", "3")
    behind(installed)
    mark = len(installed.moto.writes())
    done = update(installed)
    assert done.code == 1, done.output[-3000:]
    assert "is still up" in done.output
    assert "It is draining and I changed nothing else" in done.output
    assert "uv run relay-cloud update" in done.output
    assert actions(installed, mark) == ["ssm:PutParameter"]
    assert release_parameter(installed.moto) == installed.head


def test_going_back_is_refused_with_nothing_written_while_the_worker_is_up(
    installed: Installed, tmp_path_factory: pytest.TempPathFactory
) -> None:
    drift(installed.moto)
    earlier = git(installed.root, "rev-parse", "HEAD~1")
    clone = tmp_path_factory.mktemp("back") / "relay"
    released = clone_at(installed.root, clone, installed.head)
    git(clone, "reset", "-q", "--soft", earlier)
    installed.moto.client("ssm").put_parameter(
        Name=RELEASE, Value=installed.head, Type="String", Overwrite=True
    )
    installed.moto.client("ec2").start_instances(InstanceIds=[machine_id(installed.moto)])
    done = refused(installed, "Going back to an older commit", "--allow-older", released=released)
    assert "Try again once it has stopped" in done.output

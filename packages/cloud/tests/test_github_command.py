"""The App step tells the owner to run the command that is running, and `up` by default."""

from relay_cloud import github_step
from relay_cloud.github_step import Step
from relay_cloud.github_types import Outcome, telling


def closing() -> str:
    return " ".join(github_step.closing(Step(Outcome("skipped"))))


def test_the_messages_name_up_unless_another_command_is_running() -> None:
    assert "`uv run relay-cloud up` again" in closing()
    with telling("uv run relay-cloud finish"):
        assert "`uv run relay-cloud finish` again" in closing()
        assert "relay-cloud up" not in closing()
    assert "`uv run relay-cloud up` again" in closing()

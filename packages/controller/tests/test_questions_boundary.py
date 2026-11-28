"""A scripted run asks, the owner answers with agentctl, the controller goes on to publishing.

Both commands pick their store from RELAY_STORE or the cloud variables, as a shell would set
them. Nothing in the commands or the store is patched; the fixture only gives the DynamoDB
client a key DynamoDB Local accepts.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from slice_support import GOOD, altered, submit_slice_to
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.main import main
from relay_controller.scripted import Step
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState
from relay_store.backend import Backend, open_backend
from repo_fixture import Repo

QUESTION = AskedQuestion(
    kind=QuestionKind.CONFLICT,
    text="The check wants reach in the notes and the brief wants none. Which wins?",
    choices=("The check", "The brief"),
)
ASK = Step(
    status=ResultStatus.BLOCKED, summary="the check and the brief disagree", questions=(QUESTION,)
)


@pytest.fixture(params=["file", "cloud"])
def backend(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Backend:
    """The store both commands read from the environment, as a shell would set it."""
    if request.param == "file":
        monkeypatch.setenv("RELAY_STORE", str(tmp_path / "store"))
        return open_backend(None)
    environment: dict[str, str] = request.getfixturevalue("cloud_environment")
    return open_backend(None, environment)


def test_a_run_asks_is_answered_with_agentctl_and_the_rerun_ends_at_publishing(
    backend: Backend, repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs, at=datetime.now(UTC))
    script = tmp_path / "script.json"
    script.write_text(altered(api=(ASK, *GOOD.tasks["api"])).model_dump_json())
    runner = CliRunner()

    assert main(["run", run_id, "--script", str(script)]) == 1
    assert "needs_input" in capsys.readouterr().out
    assert backend.records.run(run_id).state is RunState.NEEDS_INPUT

    listed = runner.invoke(app, ["questions"])
    assert listed.exit_code == 0
    assert "question  api-1-1" in listed.output
    assert QUESTION.text in listed.output

    again = main(["run", run_id, "--script", str(script)])
    assert again == 1
    assert "waiting  api-1-1  task api" in capsys.readouterr().out

    answered = runner.invoke(app, ["answer", run_id[:8], "api-1-1", "--choice", "2"])
    assert (answered.exit_code, answered.output.strip()) == (0, "answered api-1-1")
    assert (
        runner.invoke(app, ["questions"]).output.strip() == "no question is waiting for an answer"
    )

    assert main(["run", run_id, "--script", str(script)]) == 0
    assert f"run {run_id}  publishing" in capsys.readouterr().out
    assert backend.records.run(run_id).state is RunState.PUBLISHING
    (stored,) = backend.records.questions(run_id)
    assert (stored.answer, stored.pending) == ("The brief", False)
    attempts = backend.records.attempts(run_id, "api")
    assert [(a.number, a.state.value) for a in attempts] == [(1, "rejected"), (2, "accepted")]

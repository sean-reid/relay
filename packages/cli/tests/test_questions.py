"""agentctl questions and answer, on the file store and on DynamoDB Local."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_cli.main import app
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_store.backend import Backend, file_backend

runner = CliRunner()
AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
TEXT = "The check wants A and the brief wants B.\nUnder A I add a flag."


class Where:
    def __init__(self, backend: Backend, arguments: list[str]) -> None:
        self.backend, self.arguments = backend, arguments
        self.run_id = submit_run(backend.records, Bundle())

    def ask(
        self, position: int = 1, minutes: int = 0, choices: tuple[str, ...] = ("A", "B")
    ) -> Question:
        asked = raised(
            AskedQuestion(kind=QuestionKind.CONFLICT, text=TEXT, choices=choices),
            run_id=self.run_id,
            task_id="rust-implementation",
            attempt_id="rust-implementation-1",
            number=1,
            position=position,
            asked_by=Asker.WORKER,
            at=AT + timedelta(minutes=minutes),
        )
        self.backend.records.ask([asked])
        return asked

    def run(self, *command: str) -> tuple[int, str]:
        result = runner.invoke(app, [*command, *self.arguments])
        return result.exit_code, result.output


@pytest.fixture(params=["file", "cloud"])
def where(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Where:
    if request.param == "file":
        store = tmp_path / "store"
        return Where(file_backend(store), ["--store", str(store)])
    cloud: Backend = request.getfixturevalue("cloud")
    monkeypatch.setattr("relay_cli.questions.open_backend", lambda store: cloud)
    return Where(cloud, [])


def test_the_list_shows_each_pending_question_in_a_block(where: Where) -> None:
    asked = where.ask()
    code, output = where.run("questions")
    assert code == 0
    for shown in (
        f"question  {asked.question_id}",
        f"run       {where.run_id}",
        "task      rust-implementation",
        "kind      conflict",
        "  The check wants A and the brief wants B.",
        "  Under A I add a flag.",
        "  1  A",
        "  2  B",
    ):
        assert shown in output


def test_a_list_with_nothing_waiting_says_so(where: Where) -> None:
    code, output = where.run("questions")
    assert (code, output.strip()) == (0, "no question is waiting for an answer")


def test_a_run_lists_every_question_with_the_answers(where: Where) -> None:
    first, second = where.ask(1, 0), where.ask(2, 1)
    where.backend.records.answer_question(first, "A", OWNER, AT)
    code, output = where.run("questions", where.run_id[:8])
    assert code == 0
    assert output.index(first.question_id) < output.index(second.question_id)
    assert "answered by" in output
    code, pending = where.run("questions")
    assert first.question_id not in pending
    assert second.question_id in pending


def test_a_choice_fills_the_answer(where: Where) -> None:
    asked = where.ask()
    code, output = where.run("answer", where.run_id[:8], asked.question_id, "--choice", "2")
    assert (code, output.strip()) == (0, f"answered {asked.question_id}")
    (stored,) = where.backend.records.questions(where.run_id)
    assert (stored.answer, stored.pending) == ("B", False)
    assert stored.answered_by is not None
    assert stored.answered_by.kind.value == "owner"


def test_text_is_stored_as_given(where: Where) -> None:
    asked = where.ask()
    said = "Use B; also $(touch /tmp/x) and `rm -rf` stay words"
    code, _ = where.run("answer", where.run_id, asked.question_id, said)
    assert code == 0
    assert where.backend.records.questions(where.run_id)[0].answer == said


def test_a_second_answer_is_refused_in_a_sentence_and_the_first_stands(where: Where) -> None:
    asked = where.ask()
    where.run("answer", where.run_id, asked.question_id, "first")
    code, output = where.run("answer", where.run_id, asked.question_id, "second")
    assert code == 1
    assert (
        output.strip()
        == f"question {asked.question_id} was already answered; the first answer stands"
    )
    assert where.backend.records.questions(where.run_id)[0].answer == "first"


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        (["--choice", "3"], "has no choice 3; it has 1 to 2"),
        (["--choice", "0"], "has no choice 0; it has 1 to 2"),
        (["text", "--choice", "1"], "text or with --choice, one of the two"),
        ([], "text or with --choice, one of the two"),
        (["   "], "the answer is empty"),
        (["x" * 2001], "the answer is 2001 characters; the limit is 2000"),
    ],
)
def test_bad_input_exits_2_and_stores_nothing(where: Where, extra: list[str], said: str) -> None:
    asked = where.ask()
    code, output = where.run("answer", where.run_id, asked.question_id, *extra)
    assert code == 2
    assert said in output
    assert where.backend.records.questions(where.run_id) == (asked,)


def test_an_answer_of_exactly_2000_characters_is_taken(where: Where) -> None:
    asked = where.ask()
    code, _ = where.run("answer", where.run_id, asked.question_id, "x" * 2000)
    assert code == 0


def test_an_unknown_question_or_run_exits_2(where: Where) -> None:
    where.ask()
    code, output = where.run("answer", where.run_id, "no-such-1-1", "yes")
    assert code == 2
    assert f"run {where.run_id} has no question no-such-1-1" in output
    code, output = where.run("answer", "0194f5a0-0000-7000-8000-000000000009", "api-1-1", "yes")
    assert code == 2
    assert "no run" in output
    code, output = where.run("questions", "0194f5a0-0000-7000-8000-000000000009")
    assert code == 2


def test_control_characters_in_a_question_do_not_reach_the_terminal(where: Where) -> None:
    asked = raised(
        AskedQuestion(kind=QuestionKind.OTHER, text="before\x1b[31mred\x07after"),
        run_id=where.run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=1,
        asked_by=Asker.CONTROLLER,
        at=AT,
    )
    where.backend.records.ask([asked])
    _, output = where.run("questions")
    assert "\x1b" not in output
    assert "\x07" not in output
    assert "before[31mredafter" in output

"""agentctl questions and answer, on the file store and on DynamoDB Local."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from bundle_fixture import Bundle
from records_fixture import damage, submit_run
from relay_cli.main import app
from relay_controller.questions import ask
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import STOP, AskedQuestion, Asker, Question, QuestionKind, raised
from relay_store.backend import Backend, file_backend
from relay_store.errors import StoreUnavailableError
from relay_store.summary import refresh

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
    monkeypatch.delenv("RELAY_API_URL", raising=False)
    request.getfixturevalue("cloud_environment")
    cloud: Backend = request.getfixturevalue("cloud")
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
    assert "answered 2026-11-27 09:00 UTC by owner" in output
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


def test_a_choice_on_a_question_with_no_choices_is_refused(where: Where) -> None:
    asked = where.ask(choices=())
    code, output = where.run("answer", where.run_id, asked.question_id, "--choice", "1")
    assert code == 2
    assert f"question {asked.question_id} has no choice 1; it has none" in output
    assert where.backend.records.questions(where.run_id) == (asked,)


def test_the_cloud_store_is_chosen_by_the_environment_alone(
    cloud: Backend, cloud_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAY_API_URL", raising=False)
    here = Where(cloud, [])
    asked = here.ask()
    assert cloud_environment["RELAY_TABLE_NAME"]
    code, output = here.run("questions")
    assert code == 0
    assert asked.question_id in output
    code, output = here.run("answer", here.run_id, asked.question_id, "--choice", "1")
    assert (code, output.strip()) == (0, f"answered {asked.question_id}")


def test_answering_refreshes_the_summary_the_run_card_shows(where: Where) -> None:
    asked = where.ask()
    assert refresh(where.backend.records, where.backend.evidence, where.run_id) is None
    held = where.backend.records.summaries([where.run_id])[where.run_id]
    assert held.blocker == "1 question waits for your answer, on rust-implementation."
    code, _ = where.run("answer", where.run_id, asked.question_id, "yes")
    assert code == 0
    after = where.backend.records.summaries([where.run_id])[where.run_id]
    assert after.blocker is None


def test_a_summary_that_cannot_be_refreshed_is_reported_and_the_answer_stands(
    where: Where, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = where.ask()

    def refuse(self: object, summary: object) -> None:
        raise StoreUnavailableError("the table is somewhere secret")

    monkeypatch.setattr(type(where.backend.records), "save_summary", refuse)
    code, output = where.run("answer", where.run_id, asked.question_id, "yes")
    assert code == 0
    assert f"answered {asked.question_id}" in output
    assert "the run's summary was not refreshed (StoreUnavailableError)" in output
    assert "secret" not in output
    (stored,) = where.backend.records.questions(where.run_id)
    assert stored.answer == "yes"


def test_an_answered_question_shows_when_it_was_answered(where: Where) -> None:
    asked = where.ask()
    where.backend.records.answer_question(asked, "yes", OWNER, AT + timedelta(hours=2))
    code, output = where.run("questions", where.run_id)
    assert code == 0
    assert "answered 2026-11-27 11:00 UTC by owner" in output


def test_an_answered_question_says_so_before_the_text_is_checked(where: Where) -> None:
    asked = where.ask()
    where.run("answer", where.run_id, asked.question_id, "first")
    code, output = where.run("answer", where.run_id, asked.question_id, "x" * 3000)
    assert code == 1
    assert "was already answered; the first answer stands" in output
    assert "characters" not in output


def test_dropping_a_controller_question_says_the_task_will_fail(where: Where) -> None:
    asked = raised(
        AskedQuestion(
            kind=QuestionKind.STUCK, text="Stuck.", choices=("Try again", "Stop this task")
        ),
        run_id=where.run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-2",
        number=2,
        position=1,
        asked_by=Asker.CONTROLLER,
        at=AT,
    )
    where.backend.records.ask([asked])
    code, output = where.run("answer", where.run_id, asked.question_id, "--choice", "2")
    assert code == 0
    assert "task rust-implementation will be failed when the run is next worked" in output


def test_a_worker_question_that_offers_the_drop_choice_prints_no_such_line(where: Where) -> None:
    asked = where.ask(choices=("Drop the task", "Go on"))
    code, output = where.run("answer", where.run_id, asked.question_id, "--choice", "1")
    assert code == 0
    assert "will be failed" not in output


def test_the_last_choice_of_a_stored_worker_question_stops_the_task(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    backend = file_backend(store)
    run_id = submit_run(backend.records, Bundle())
    asked = raised(
        AskedQuestion(kind=QuestionKind.CONFLICT, text=TEXT, choices=("A", "B")),
        run_id=run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=1,
        asked_by=Asker.WORKER,
        at=AT,
    )
    ask(backend.records, [asked])
    listed = runner.invoke(app, ["questions", "--store", str(store)])
    assert f"  3  {STOP}" in listed.output
    result = runner.invoke(
        app, ["answer", run_id, asked.question_id, "--choice", "3", "--store", str(store)]
    )
    assert result.exit_code == 0, result.output
    assert "task rust-implementation will be failed when the run is next worked" in result.output
    (stored,) = backend.records.questions(run_id)
    assert stored.answer == STOP


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("stop this task\n", STOP),
        (" STOP THIS TASK ", STOP),
        ("please stop this task", "please stop this task"),
    ],
)
def test_a_typed_stop_is_stored_as_the_exact_label_and_other_text_as_given(
    where: Where, typed: str, stored: str
) -> None:
    asked = where.ask()
    code, output = where.run("answer", where.run_id, asked.question_id, typed)
    assert code == 0
    assert ("will be failed" in output) is (stored == STOP)
    (done,) = where.backend.records.questions(where.run_id)
    assert done.answer == stored


def test_a_damaged_question_is_named_on_stderr_and_the_rest_are_listed(where: Where) -> None:
    sound, broken = where.ask(1, 0), where.ask(2, 1)
    damage(where.backend.records, broken)
    code, output = where.run("questions")
    assert code == 0
    assert sound.question_id in output
    assert (
        f"question {broken.question_id} of run {where.run_id} is damaged and was left out" in output
    )
    code, output = where.run("questions", where.run_id)
    assert f"question {broken.question_id} of run {where.run_id} is damaged" in output
    code, output = where.run("answer", where.run_id, broken.question_id, "yes")
    assert code == 2
    assert (
        f"question {broken.question_id} of run {where.run_id} is damaged and cannot be read"
        in output
    )

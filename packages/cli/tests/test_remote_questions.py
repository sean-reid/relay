"""agentctl questions, answer and publish against the real API application over the file store."""

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import typer
from idp_fixture import FakeIdp
from test_remote import cli, login
from test_remote import configured as configured

import s3_server
from api_server import READ_ONLY, access_token, make_app, serve
from bundle_fixture import Bundle
from records_fixture import damage, move, submit_run
from relay_auth.netio import Reply
from relay_auth.netio import send as real_send
from relay_cli.remote import RemoteError
from relay_cli.remote_commands import refused
from relay_cli.remote_questions import of_run as original
from relay_cli.remote_questions import pending
from relay_domain.bundle import BundleIndex
from relay_domain.events import Actor, ActorKind
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_domain.states import RunState
from relay_store.backend import Backend, file_backend
from relay_store.s3 import S3Inputs

AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
TEXT = "The check wants A and the brief wants B.\nUnder A I add a flag."
SOMEONE = Actor(kind=ActorKind.OWNER, id="someone")
RECORDED = "the request is recorded; the worker machine publishes it"


class BundleInputs(S3Inputs):
    """Inputs that answer the two reads a run's detail makes from one bundle, with no bucket."""

    def __init__(self, bundle: Bundle, cache: Path) -> None:
        super().__init__("none", s3_server.client_for(s3_server.closed_endpoint()), cache)
        self.bundle = bundle

    def index(self, content_sha256: str) -> BundleIndex:
        return self.bundle.index()

    def manifest(self, content_sha256: str) -> RunManifest:
        return RunManifest.model_validate(load_yaml(self.bundle.files["run.yaml"].decode()))


@pytest.fixture
def store(tmp_path: Path) -> Backend:
    return file_backend(tmp_path / "store")


@pytest.fixture
def api(store: Backend, idp: FakeIdp, tmp_path: Path) -> Iterator[str]:
    behind = replace(store, inputs=BundleInputs(Bundle(), tmp_path / "cache"))
    with serve(make_app(behind, idp)) as url:
        yield url


@pytest.fixture
def run(store: Backend) -> str:
    return submit_run(store.records, Bundle())


def ask(
    store: Backend,
    run: str,
    position: int = 1,
    choices: tuple[str, ...] = ("A", "B"),
    kind: QuestionKind = QuestionKind.CONFLICT,
) -> Question:
    asked = raised(
        AskedQuestion(kind=kind, text=TEXT, choices=choices),
        run_id=run,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=position,
        asked_by=Asker.WORKER,
        at=AT + timedelta(minutes=position),
    )
    store.records.ask([asked])
    return asked


def stored(store: Backend, run: str) -> tuple[Question, ...]:
    return store.records.questions(run)


def publishing(store: Backend, run: str) -> None:
    current = store.records.run(run)
    for target in (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING):
        current = move(store.records, current, target)


def help_of(*command: str) -> str:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", cli(*command, "--help").output)
    return " ".join(plain.split())


def test_questions_lists_what_waits_with_numbered_choices(
    configured: str, store: Backend, run: str
) -> None:
    asked = ask(store, run)
    result = cli("questions")
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == f"question  {asked.question_id}"
    assert f"run       {run}" in lines
    assert "kind      conflict" in lines
    assert "  The check wants A and the brief wants B." in lines
    assert lines[-3:] == ["choices", "  1  A", "  2  B"]


def test_questions_without_choices_prints_no_choices_block(
    configured: str, store: Backend, run: str
) -> None:
    ask(store, run, choices=())
    result = cli("questions")
    assert result.exit_code == 0, result.output
    assert "choices" not in result.output


def test_a_run_lists_every_question_with_the_answer_by_prefix(
    configured: str, store: Backend, run: str
) -> None:
    first, second = ask(store, run, 1), ask(store, run, 2)
    assert cli("answer", run, first.question_id, "go").exit_code == 0
    result = cli("questions", run[:8])
    assert result.exit_code == 0, result.output
    assert first.question_id in result.output
    assert second.question_id in result.output
    assert "answered 2" in result.output
    waiting = cli("questions").output
    assert first.question_id not in waiting
    assert second.question_id in waiting


def test_nothing_waiting_and_a_run_that_asked_nothing_are_said_plainly(
    configured: str, run: str
) -> None:
    assert cli("questions").output.strip() == "no question is waiting for an answer"
    assert cli("questions", run).output.strip() == f"run {run} asked no question"
    unknown = cli("questions", "ffffffff")
    assert (unknown.exit_code, "no run ffffffff" in unknown.output) == (2, True)


def test_a_damaged_question_is_named_and_the_rest_are_listed(
    configured: str, store: Backend, run: str
) -> None:
    sound, broken = ask(store, run, 1), ask(store, run, 2)
    damage(store.records, broken)
    result = cli("questions")
    assert result.exit_code == 0, result.output
    assert sound.question_id in result.output
    assert (
        f"question {broken.question_id} of run {run} is damaged and was left out" in result.output
    )


def test_an_answer_by_text_is_stored_as_the_owner(
    configured: str, store: Backend, run: str
) -> None:
    asked = ask(store, run)
    result = cli("answer", run[:8], asked.question_id, "Use A, with the flag.")
    assert (result.exit_code, result.output.strip()) == (0, f"answered {asked.question_id}")
    (done,) = stored(store, run)
    assert done.answer == "Use A, with the flag."
    assert done.answered_by is not None
    assert done.answered_by.kind.value == "owner"


def test_an_answer_by_choice_stores_the_choice_text(
    configured: str, store: Backend, run: str
) -> None:
    asked = ask(store, run)
    assert cli("answer", run, asked.question_id, "--choice", "2").exit_code == 0
    assert stored(store, run)[0].answer == "B"


def test_dropping_a_controller_question_says_the_task_will_fail(
    configured: str, store: Backend, run: str
) -> None:
    asked = raised(
        AskedQuestion(
            kind=QuestionKind.STUCK, text="Stuck.", choices=("Try again", "Stop this task")
        ),
        run_id=run,
        task_id="rust-implementation",
        attempt_id="rust-implementation-2",
        number=2,
        position=1,
        asked_by=Asker.CONTROLLER,
        at=AT,
    )
    store.records.ask([asked])
    result = cli("answer", run, asked.question_id, "--choice", "2")
    assert result.exit_code == 0, result.output
    assert "task rust-implementation will be failed when the run is next worked" in result.output


@pytest.mark.parametrize(
    "arguments",
    [
        ("both", "--choice", "1"),
        ("--choice", "3"),
        ("--choice", "0"),
        ("",),
        ("   ",),
        ("x" * 2001,),
    ],
)
def test_an_answer_that_cannot_be_given_is_refused_and_nothing_is_stored(
    configured: str, store: Backend, run: str, arguments: tuple[str, ...]
) -> None:
    asked = ask(store, run)
    result = cli("answer", run, asked.question_id, *arguments)
    assert result.exit_code == 2
    assert "Traceback" not in result.output
    assert stored(store, run) == (asked,)


def test_a_text_of_two_thousand_characters_is_taken(
    configured: str, store: Backend, run: str
) -> None:
    asked = ask(store, run)
    assert cli("answer", run, asked.question_id, "x" * 2000).exit_code == 0
    assert len(stored(store, run)[0].answer or "") == 2000


def test_an_answered_question_is_refused_and_the_first_answer_stands(
    configured: str, store: Backend, run: str
) -> None:
    asked = ask(store, run)
    assert cli("answer", run, asked.question_id, "first").exit_code == 0
    again = cli("answer", run, asked.question_id, "second")
    assert again.exit_code == 1
    assert (
        again.output.strip()
        == f"question {asked.question_id} was already answered; the first answer stands"
    )
    assert stored(store, run)[0].answer == "first"


def test_a_question_answered_after_it_was_read_is_refused_by_the_api(
    configured: str, store: Backend, run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = ask(store, run)

    def read_then_answer(client: Any, run_id: str) -> Any:
        found = original(client, run_id)
        store.records.answer_question(asked, "elsewhere", SOMEONE, AT)
        return found

    monkeypatch.setattr("relay_cli.questions.of_run", read_then_answer)
    result = cli("answer", run, asked.question_id, "mine")
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert stored(store, run)[0].answer == "elsewhere"


def test_a_stale_version_is_a_refusal_to_list_again(
    configured: str, store: Backend, run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = ask(store, run)

    def read_stale(client: Any, run_id: str) -> Any:
        found, damaged = original(client, run_id)
        return [item.model_copy(update={"version": item.version + 5}) for item in found], damaged

    monkeypatch.setattr("relay_cli.questions.of_run", read_stale)
    result = cli("answer", run, asked.question_id, "mine")
    assert result.exit_code == 1
    assert (
        result.output.strip()
        == f"question {asked.question_id} changed since you read it; list it again"
    )
    assert stored(store, run)[0].answer is None


def test_an_unknown_question_is_named(configured: str, store: Backend, run: str) -> None:
    ask(store, run)
    result = cli("answer", run, "rust-implementation-9-9", "yes")
    assert result.exit_code == 2
    assert f"run {run} has no question rust-implementation-9-9" in result.output


def test_a_read_only_login_cannot_answer_but_can_read(
    configured: str, store: Backend, run: str, idp: FakeIdp, auth_directory: Path
) -> None:
    asked = ask(store, run)
    login(idp, auth_directory, token=access_token(idp, READ_ONLY))
    assert cli("questions").exit_code == 0
    result = cli("answer", run, asked.question_id, "yes")
    assert result.exit_code == 1
    assert stored(store, run)[0].answer is None


def test_publish_asks_the_api_and_a_second_ask_says_it_was_already_made(
    configured: str, store: Backend, run: str
) -> None:
    publishing(store, run)
    first = cli("publish", run[:8])
    assert first.exit_code == 0, first.output
    assert first.output.splitlines() == [f"publish requested for run {run}", RECORDED]
    request = store.records.publish_request(run)
    assert request is not None
    assert request.run_version == store.records.run(run).version

    second = cli("publish", run)
    assert second.exit_code == 0, second.output
    assert second.output.splitlines() == [f"publish was already requested for run {run}", RECORDED]
    assert store.records.publish_request(run) == request
    assert store.records.run(run).state is RunState.PUBLISHING


@pytest.mark.parametrize("state", [RunState.QUEUED, RunState.RUNNING])
def test_publish_on_a_run_that_is_not_publishing_says_so_and_records_nothing(
    configured: str, store: Backend, run: str, state: RunState
) -> None:
    if state is RunState.RUNNING:
        move(store.records, store.records.run(run), state)
    result = cli("publish", run)
    assert result.exit_code == 1
    assert (
        result.output.strip() == f"run {run} is {state.value}, not publishing; nothing to publish"
    )
    assert store.records.publish_request(run) is None


def test_publish_names_an_unknown_run_and_a_read_only_login_is_refused(
    configured: str, store: Backend, run: str, idp: FakeIdp, auth_directory: Path
) -> None:
    publishing(store, run)
    unknown = cli("publish", "ffffffff")
    assert (unknown.exit_code, "no run ffffffff" in unknown.output) == (2, True)
    login(idp, auth_directory, token=access_token(idp, READ_ONLY))
    refused = cli("publish", run)
    assert refused.exit_code == 1
    assert store.records.publish_request(run) is None


@pytest.mark.parametrize("extra", [["--remote", "elsewhere"], ["--as", "owner"], ["--requested"]])
def test_publish_with_a_remote_an_identity_or_requested_stays_off_the_api(
    configured: str, extra: list[str]
) -> None:
    arguments = ["abcd1234", *extra] if "--requested" not in extra else extra
    result = cli("publish", *arguments)
    assert result.exit_code == 2
    assert "pass --store" in result.output


def test_an_answer_stored_before_a_503_reply_is_still_this_answer(
    configured: str, store: Backend, run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = ask(store, run)
    lost: list[str] = []

    def lose_first_reply(method: str, url: str, **options: Any) -> Reply:
        reply = real_send(method, url, **options)
        if method == "POST" and url.endswith("/answer") and not lost:
            lost.append(url)
            return Reply(503, {"retry-after": "0"}, b"")
        return reply

    monkeypatch.setattr("relay_cli.remote.send", lose_first_reply)
    result = cli("answer", run, asked.question_id, "mine")
    assert (result.exit_code, result.output.strip()) == (0, f"answered {asked.question_id}")
    assert len(lost) == 1
    assert stored(store, run)[0].answer == "mine"


def test_a_different_stored_answer_after_a_retry_is_still_refused(
    configured: str, store: Backend, run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = ask(store, run)
    store.records.answer_question(asked, "theirs", SOMEONE, AT)
    monkeypatch.setattr("relay_cli.questions.of_run", lambda client, run_id: ([asked], []))
    result = cli("answer", run, asked.question_id, "mine")
    assert result.exit_code == 1
    assert "was already answered; the first answer stands" in result.output
    assert stored(store, run)[0].answer == "theirs"


def test_a_blank_choice_label_is_refused_by_name_before_anything_is_sent(
    configured: str, store: Backend, run: str
) -> None:
    asked = ask(store, run, choices=("A", "   "))
    result = cli("answer", run, asked.question_id, "--choice", "2")
    assert result.exit_code == 2
    assert f"choice 2 of question {asked.question_id} cannot be sent" in result.output
    assert "nothing was queued" not in result.output
    assert stored(store, run) == (asked,)


@pytest.mark.parametrize("hint", [None, "try again"])
def test_the_422_hint_is_printed_only_when_the_command_gives_one(
    capsys: pytest.CaptureFixture[str], hint: str | None
) -> None:
    with pytest.raises(typer.Exit) as stopped, refused(hint):
        raise RemoteError(422, "invalid_answer", "The answer is empty.")
    assert stopped.value.exit_code == 1
    err = capsys.readouterr().err
    assert "The answer is empty." in err
    assert ("try again" in err) == (hint is not None)
    assert "nothing was queued" not in err


def test_a_listing_over_several_pages_follows_the_cursor_to_the_end(
    configured: str, store: Backend, run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("relay_cli.remote_questions.PAGE_SIZE", 1)
    asked = [ask(store, run, position) for position in (1, 2, 3)]
    result = cli("questions")
    assert result.exit_code == 0, result.output
    found = re.findall(r"^question  (\S+)$", result.output, re.MULTILINE)
    assert found == [item.question_id for item in asked]


class Pages:
    def __init__(self, cursors: list[Any]) -> None:
        self.cursors = iter(cursors)

    def json(self, method: str, path: str, **options: Any) -> Any:
        return {"items": [], "next": next(self.cursors), "damaged": []}


@pytest.mark.parametrize("cursors", [["a", "a"], [""], ["a", "b", "a"]])
def test_a_cursor_that_is_empty_or_repeats_stops_the_listing(cursors: list[Any]) -> None:
    with pytest.raises(RemoteError, match="does not advance"):
        pending(Pages(cursors))  # type: ignore[arg-type]


def test_a_listing_stops_at_the_page_cap_with_a_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("relay_cli.remote_questions.MAX_PAGES", 3)
    with pytest.raises(RemoteError, match="more than 3 pages"):
        pending(Pages(["a", "b", "c", "d"]))  # type: ignore[arg-type]


def test_the_damaged_line_cannot_carry_control_characters(
    configured: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "relay_cli.questions.pending", lambda client: ([], [("run\x1b[31m", "q\x07")])
    )
    result = cli("questions")
    assert "\x1b" not in result.output
    assert "\x07" not in result.output
    assert "question q of run run[31m is damaged and was left out" in result.output


def test_the_cloud_variables_and_an_api_url_without_a_store_take_the_api_path(
    configured: str, store: Backend, run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("RELAY_TABLE_NAME", "RELAY_INPUTS_BUCKET", "RELAY_EVIDENCE_BUCKET"):
        monkeypatch.setenv(name, "unreachable")
    monkeypatch.delenv("RELAY_STORE", raising=False)
    asked = ask(store, run)
    assert asked.question_id in cli("questions").output
    answer = cli("answer", run, asked.question_id, "--choice", "1")
    assert (answer.exit_code, stored(store, run)[0].answer) == (0, "A")
    publishing(store, run)
    published = cli("publish", run)
    assert published.exit_code == 0, published.output
    assert store.records.publish_request(run) is not None


def test_the_help_of_each_command_names_its_modes() -> None:
    assert "Reads the API when an API URL is set and --store is not" in help_of("questions")
    answer = help_of("answer")
    assert "the answer goes to the API, which wakes the worker" in answer
    assert "stored in the file store, and the run goes on when you run the controller" in answer
    publish = help_of("publish")
    assert "none of --store, --remote, --as owner or --requested, it asks the API" in publish
    assert "the worker machine pushes the branch and opens the pull request" in publish
    assert "--store, --remote, --as owner and --requested force a push from this machine" in publish
    assert "Without an API URL it pushes the branch" in publish
    assert "--requested publishes as the app every run whose owner asked" in publish
    assert "--api-url" in help_of("questions")

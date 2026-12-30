import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import httpx2
import pytest

from relay_controller import detecting
from relay_controller.channels import PushoverChannel, notice_of, pushover_from_environment
from relay_controller.messages import Ident, Kind, Message, compose, defaulted_key, question_key
from relay_controller.sns_channel import SnsChannel
from relay_domain import notice as contract
from relay_domain import pushover
from relay_domain.answer_link import Claims, option_of, verify
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import STOP, Asker, Question, QuestionKind
from relay_domain.runs import RunRecord
from relay_domain.states import RunState

DASHBOARD = "https://dash.example.net"
KEY = "answer-link-key-for-tests-0123456789abcdef"
RUN_ID = "0194f5a0-0000-7000-8000-000000000001"
PROJECT = "finite-model"
CUTOVER = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)
ASKED = CUTOVER + timedelta(minutes=5)


def run(state: RunState) -> RunRecord:
    return RunRecord(
        schema_version="1.0",
        run_id=RUN_ID,
        idempotency_key="key",
        project_id=PROJECT,
        repository="OWNER/REPO",
        source_commit="a" * 40,
        target_branch="main",
        input_revision="b" * 64,
        manifest_sha256="c" * 64,
        budget_total_usd=Decimal("5"),
        state=state,
        version=4,
        submitted_at=CUTOVER - timedelta(hours=1),
        updated_at=ASKED,
        deadline_at=ASKED + timedelta(hours=2),
    )


def question(position: int, at: datetime) -> Question:
    return Question(
        schema_version="1.0",
        question_id=f"api-1-{position}",
        run_id=RUN_ID,
        task_id="api",
        attempt_id="api-1",
        kind=QuestionKind.OTHER,
        text="which one",
        asked_by=Asker.WORKER,
        asked_at=at,
    )


def first_message(
    kind: QuestionKind = QuestionKind.CONFLICT, choices: tuple[str, ...] = ("A", "B")
) -> Message:
    asked = question(1, ASKED).model_copy(update={"kind": kind, "choices": choices})
    (found,) = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, [asked], CUTOVER)
    return found


def token_of(link: str | None) -> str:
    assert link is not None
    parts = urlsplit(link)
    assert parts.netloc == "dash.example.net"
    assert parts.path.startswith("/a/")
    return parts.path.removeprefix("/a/")


def test_a_question_notice_links_to_the_page_that_answers_it() -> None:
    message = first_message()
    link = notice_of(message, DASHBOARD, KEY.encode()).link
    claims = verify(KEY.encode(), token_of(link), ASKED)
    assert claims == Claims(RUN_ID, "api-1-1", 0, ASKED + timedelta(hours=24))


def test_the_notice_text_is_the_same_with_and_without_the_key() -> None:
    message = first_message()
    signed, plain = notice_of(message, DASHBOARD, KEY.encode()), notice_of(message, DASHBOARD)
    assert (signed.title, signed.body) == (plain.title, plain.body)
    assert KEY not in repr(signed)
    assert plain.link == f"{DASHBOARD}/questions#question-{RUN_ID}-api-1-1"


@pytest.mark.parametrize(
    ("kind", "choices", "asker", "linked"),
    [
        (QuestionKind.CONFLICT, ("A", "B"), Asker.WORKER, True),
        (QuestionKind.OTHER, ("A", "B"), Asker.WORKER, True),
        (QuestionKind.DEPENDENCY, ("A", "B"), Asker.WORKER, True),
        (QuestionKind.BUDGET, ("A", "B"), Asker.WORKER, False),
        (QuestionKind.SCOPE, ("A", "B"), Asker.WORKER, False),
        (QuestionKind.CONFLICT, (), Asker.WORKER, False),
        (QuestionKind.STUCK, ("Try again", "Stop this task"), Asker.CONTROLLER, True),
        (QuestionKind.OTHER, ("Try again", "Stop this task"), Asker.CONTROLLER, True),
        (
            QuestionKind.OTHER,
            ("Run the plan", "Run the task as written", "Stop this task"),
            Asker.CONTROLLER,
            False,
        ),
        (QuestionKind.SCOPE, ("Approve", "Decline"), Asker.CONTROLLER, False),
        (QuestionKind.BUDGET, ("Approve", "Decline"), Asker.CONTROLLER, False),
    ],
)
def test_only_a_question_a_link_may_answer_gets_one(
    kind: QuestionKind, choices: tuple[str, ...], asker: Asker, linked: bool
) -> None:
    asked = question(1, ASKED).model_copy(
        update={"kind": kind, "choices": choices, "asked_by": asker}
    )
    (message,) = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, [asked], CUTOVER)
    assert (message.answerable is not None) is linked
    link = notice_of(message, DASHBOARD, KEY.encode()).link
    if linked:
        assert token_of(link)
    else:
        assert link == f"{DASHBOARD}/questions#question-{RUN_ID}-api-1-1"


def test_the_link_expires_a_day_after_the_question_was_asked_however_late_it_is_sent() -> None:
    link = notice_of(first_message(), DASHBOARD, KEY.encode()).link
    token = token_of(link)
    assert verify(KEY.encode(), token, ASKED + timedelta(hours=23)).version == 0
    with pytest.raises(Exception, match="expired"):
        verify(KEY.encode(), token, ASKED + timedelta(hours=24))


def test_the_same_message_makes_the_same_link_every_time() -> None:
    message = first_message()
    assert notice_of(message, DASHBOARD, KEY.encode()) == notice_of(
        message, DASHBOARD, KEY.encode()
    )


def test_an_answer_version_is_not_negative() -> None:
    with pytest.raises(ValueError, match="answer version"):
        compose(
            Kind.QUESTION,
            question_key(Ident(RUN_ID), Ident("api-1")),
            project=Ident(PROJECT),
            run_id=Ident(RUN_ID),
            question_id=Ident("api-1-1"),
            count=1,
            at=ASKED,
            answer_version=-1,
        )


def test_the_link_fits_pushover_and_the_topic_notice() -> None:
    link = notice_of(first_message(), DASHBOARD, KEY.encode()).link
    assert link is not None
    assert len(link) < 512


def test_both_channels_carry_the_key_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, str]] = []

    def post(url: str, data: dict[str, str], timeout: float, stop: object) -> object:
        sent.append(data)
        return httpx2.Response(200, json={"status": 1})

    env = {
        "PUSHOVER_API_TOKEN": "t",
        "PUSHOVER_USER_KEY": "u",
        "RELAY_DASHBOARD_URL": DASHBOARD,
        "RELAY_ANSWER_LINK_KEY": KEY,
    }
    channel = pushover_from_environment(env)
    assert isinstance(channel, PushoverChannel)
    channel._post = post  # type: ignore[assignment]
    channel.send(first_message())
    assert verify(KEY.encode(), token_of(sent[0]["url"]), ASKED).run_id == RUN_ID
    assert KEY not in "".join(sent[0].values())


def test_a_key_too_short_to_sign_with_is_refused() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        SnsChannel(
            "arn:aws:sns:eu-west-2:123456789012:owner", dashboard=DASHBOARD, answer_key="short"
        )
    with pytest.raises(ValueError, match="32 bytes"):
        PushoverChannel("t", "u", dashboard=DASHBOARD, answer_key="short")


def test_the_topic_message_attribute_holds_the_signed_link() -> None:
    notice = notice_of(first_message(), DASHBOARD, KEY.encode())
    link = notice.link
    assert contract.attributes(notice)[contract.LINK]["StringValue"] == link


DEFAULT_AT = datetime(2026, 11, 26, 6, 30, tzinfo=UTC)


def waiting(**more: object) -> Question:
    return question(1, ASKED).model_copy(
        update={
            "schema_version": "1.1",
            "kind": QuestionKind.CONFLICT,
            "choices": ("Keep it", "Drop it", STOP),
            "default_choice": "Drop it",
            "default_at": DEFAULT_AT,
            **more,
        }
    )


def test_the_question_notice_names_the_choice_by_number_and_when_it_is_taken() -> None:
    (found,) = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, [waiting()], CUTOVER)
    assert found.body.endswith("With no answer, choice 2 is taken at 06:30 UTC on Nov 26.")
    assert "Drop it" not in found.body
    assert len(found.body) <= 240


def test_a_question_without_a_default_keeps_its_old_notice() -> None:
    plain = question(1, ASKED).model_copy(update={"choices": ("A", "B")})
    (found,) = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, [plain], CUTOVER)
    assert "taken" not in found.body


def test_a_question_that_cannot_take_a_default_says_nothing_of_one() -> None:
    scope = waiting(kind=QuestionKind.SCOPE)
    (found,) = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, [scope], CUTOVER)
    assert "taken" not in found.body


def answered(**more: object) -> Question:
    return waiting().model_copy(
        update={
            "state": "answered",
            "answer": "Drop it",
            "answered_by": Actor(kind=ActorKind.DEFAULT, id="default"),
            "answered_at": DEFAULT_AT,
            "version": 1,
            **more,
        }
    )


def test_a_taken_default_is_told_once_under_its_own_key() -> None:
    found = detecting.defaulted(run(RunState.RUNNING), PROJECT, [answered()], CUTOVER)
    (message,) = found
    assert message.kind is Kind.QUESTION_DEFAULTED
    assert message.key == defaulted_key(Ident(RUN_ID), Ident("api-1-1"))
    assert message.body.startswith("No answer came on run")
    assert "choice 2 was taken" in message.body
    assert not message.urgent
    assert message.link == f"/runs/{RUN_ID}"
    assert notice_of(message, "https://dash.example.net").link == (
        f"https://dash.example.net/runs/{RUN_ID}"
    )


def test_an_owner_answer_or_an_older_default_is_not_told() -> None:
    owner = answered(answered_by=Actor(kind=ActorKind.OWNER, id="owner"))
    old = answered(answered_at=CUTOVER - timedelta(minutes=1))
    assert not detecting.defaulted(run(RunState.RUNNING), PROJECT, [owner, old], CUTOVER)


def test_a_default_message_takes_a_number_and_no_time() -> None:
    with pytest.raises(ValueError, match="does not take"):
        compose(
            Kind.QUESTION_DEFAULTED,
            defaulted_key(Ident(RUN_ID), Ident("api-1-1")),
            project=Ident(PROJECT),
            run_id=Ident(RUN_ID),
            question_id=Ident("api-1-1"),
            at=DEFAULT_AT,
        )


def test_with_two_pending_questions_the_notice_names_no_default() -> None:
    second = waiting().model_copy(
        update={"question_id": "api-1-2", "default_at": DEFAULT_AT - timedelta(hours=1)}
    )
    (found,) = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, [waiting(), second], CUTOVER)
    assert found.body == f"2 questions wait on run {RUN_ID[:8]} in {PROJECT}."


def option_claims(url: str | None) -> Claims:
    return verify(KEY.encode(), token_of(url), ASKED)


def options_of(message: Message) -> tuple[tuple[str, Claims], ...]:
    notice = notice_of(message, DASHBOARD, KEY.encode())
    return tuple((item.label, option_claims(item.url)) for item in notice.options)


def test_a_question_with_choices_gets_one_link_for_each_beside_the_page_link() -> None:
    message = first_message(choices=("Use A", "Use B", "Use C"))
    notice = notice_of(message, DASHBOARD, KEY.encode())
    assert [item.label for item in notice.options] == ["Use A", "Use B", "Use C"]
    for index, (label, claims) in enumerate(options_of(message)):
        assert claims == Claims(
            RUN_ID, "api-1-1", 0, ASKED + timedelta(hours=24), option_of(index, label)
        )
    assert option_claims(notice.link).option is None
    assert len({item.url for item in notice.options}) == 3


def test_the_stop_choice_has_no_link_and_the_others_keep_their_positions() -> None:
    message = first_message(choices=(STOP, "Use A", "Use B"))
    assert [(label, claims.option) for label, claims in options_of(message)] == [
        ("Use A", option_of(1, "Use A")),
        ("Use B", option_of(2, "Use B")),
    ]


@pytest.mark.parametrize(
    "choices",
    [("A", "B", "C", "D", "E"), tuple(f"{n} " + "x" * 76 for n in range(4))],
    ids=["too many", "too long for the message"],
)
def test_a_notice_whose_links_do_not_fit_keeps_the_page_link_alone(
    choices: tuple[str, ...],
) -> None:
    notice = notice_of(first_message(choices=choices), DASHBOARD, KEY.encode())
    assert notice.options == ()
    assert option_claims(notice.link).option is None


def test_the_options_that_fit_make_a_message_within_pushover_limits() -> None:
    message = first_message(choices=("x" * 80, "y" * 80))
    notice = notice_of(message, DASHBOARD, KEY.encode())
    assert len(notice.options) == 2
    assert len(pushover.message_text(notice)) <= pushover.MAX_BODY
    assert pushover.form("t", "u", notice)["html"] == "1"


def test_without_a_key_or_a_dashboard_there_are_no_option_links() -> None:
    message = first_message()
    assert notice_of(message, DASHBOARD).options == ()
    assert notice_of(message, None, KEY.encode()).options == ()


def test_a_question_with_no_choices_to_link_gets_the_dashboard_page() -> None:
    free = first_message(kind=QuestionKind.SCOPE, choices=("Approve", "Decline"))
    notice = notice_of(free, DASHBOARD, KEY.encode())
    assert notice.options == ()
    assert notice.link == f"{DASHBOARD}/questions#question-{RUN_ID}-api-1-1"


@pytest.mark.parametrize("choices", [(), (STOP,)], ids=["free text", "stop only"])
def test_a_free_text_question_gets_the_one_dashboard_page_link(choices: tuple[str, ...]) -> None:
    notice = notice_of(first_message(choices=choices), DASHBOARD, KEY.encode())
    assert notice.options == ()
    assert notice.link == f"{DASHBOARD}/questions#question-{RUN_ID}-api-1-1"
    assert "<a " not in pushover.message_text(notice)


def test_two_waiting_questions_get_the_page_link_alone() -> None:
    asked = [
        question(1, ASKED).model_copy(update={"choices": ("A", "B")}),
        question(2, ASKED).model_copy(update={"choices": ("A", "B")}),
    ]
    (found,) = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, asked, CUTOVER)
    notice = notice_of(found, DASHBOARD, KEY.encode())
    assert notice.options == ()
    assert option_claims(notice.link).question_id == "api-1-1"


def test_the_channel_posts_the_options_as_anchors_in_an_html_message() -> None:
    sent: list[dict[str, str]] = []

    def post(url: str, data: dict[str, str], timeout: float, stop: object) -> object:
        sent.append(data)
        return httpx2.Response(200, json={"status": 1})

    channel = PushoverChannel("t", "u", dashboard=DASHBOARD, answer_key=KEY, post=post)  # type: ignore[arg-type]
    channel.send(first_message(choices=("Use A", "Use B")))
    (form,) = sent
    assert form["html"] == "1"
    found = re.findall(r'<a href="([^"]+)">([^<]+)</a>', form["message"])
    assert [label for _, label in found] == ["Use A", "Use B"]
    assert option_claims(found[1][0]).option == option_of(1, "Use B")
    assert KEY not in "".join(form.values())

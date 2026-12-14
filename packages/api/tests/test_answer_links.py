"""A notification's link answers one question through the real API and the real stores."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from idp_fixture import FakeIdp

from api_server import call, make_app, queue_upload, serve
from bundle_fixture import Bundle
from records_fixture import T0
from relay_api import answer_links
from relay_domain.answer_link import Claims, mint
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

KEY = "answer-link-key-for-tests-0123456789abcdef"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def api(cloud: Backend, idp: FakeIdp) -> Iterator[str]:
    with serve(make_app(cloud, idp, answer_key=lambda: KEY)) as url:
        yield url


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(answer_links, "_now", lambda: NOW)


def make_run(api: str, idp: FakeIdp, bundle: Bundle) -> str:
    return str(queue_upload(api, idp, "k", bundle).json()["run"]["run_id"])


def ask(
    cloud: Backend,
    run_id: str,
    *,
    kind: QuestionKind = QuestionKind.CONFLICT,
    choices: tuple[str, ...] = ("Use A", "Use B"),
    by: Asker = Asker.WORKER,
    default: str | None = None,
) -> Question:
    question = raised(
        AskedQuestion(kind=kind, text="Which wins?", choices=choices, default_choice=default),
        run_id=run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=1,
        asked_by=by,
        at=T0,
        default_after=timedelta(hours=8) if default else None,
    )
    cloud.records.ask([question])
    return question


def token(question: Question, version: int | None = None, hours: int = 24, key: str = KEY) -> str:
    claims = Claims(
        question.run_id,
        question.question_id,
        question.version if version is None else version,
        NOW + timedelta(hours=hours),
    )
    return mint(key.encode(), claims)


def get(api: str, text: str) -> httpx2.Response:
    return httpx2.get(f"{api}/a/{text}", timeout=20)


def choose(api: str, text: str, index: Any) -> httpx2.Response:
    return httpx2.post(f"{api}/a/{text}/choose", json={"choice_index": index}, timeout=20)


def stored(cloud: Backend, question: Question) -> Question:
    found = cloud.records.question(question.run_id, question.question_id)
    assert found is not None
    return found


def test_a_get_shows_the_question_and_changes_nothing(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    before = stored(cloud, question)
    for _ in range(2):
        shown = get(api, token(question))
        assert shown.status_code == 200
        body = shown.json()
        assert body["question"]["text"] == "Which wins?"
        assert body == {
            "question": {
                "task_id": "rust-implementation",
                "kind": "conflict",
                "text": "Which wins?",
                "choices": ["Use A", "Use B"],
            }
        }
    assert stored(cloud, question) == before


def test_a_get_says_which_choice_is_taken_and_when(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle), default="Use B")
    shown = get(api, token(question)).json()["question"]
    assert shown["default"] == {"choice": "Use B", "at": "2026-11-25T20:00:00Z"}
    assert shown["choices"] == ["Use A", "Use B"]


def test_a_get_of_a_question_with_no_default_names_none(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    assert "default" not in get(api, token(question)).json()["question"]


def test_a_link_to_a_question_the_default_answered_is_refused(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle), default="Use B")
    actor = Actor(kind=ActorKind.DEFAULT, id="default")
    cloud.records.answer_question(question, "Use B", actor, T0 + timedelta(hours=8))
    link = token(question)
    assert get(api, link).status_code == 409
    assert choose(api, link, 0).status_code == 409
    assert stored(cloud, question).answered_by == actor


def test_a_post_answers_once_as_the_link(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    link = token(question)
    done = choose(api, link, 1)
    assert done.status_code == 200
    assert done.json() == {"answer": "Use B", "drops": False}
    given = stored(cloud, question)
    assert given.answer == "Use B"
    assert given.answered_by is not None
    assert given.answered_by.kind is ActorKind.LINK

    again = choose(api, link, 0)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "already_answered"
    assert get(api, link).status_code == 409
    assert stored(cloud, question).answer == "Use B"


def test_a_link_to_a_question_answered_in_the_dashboard_is_refused(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    path = f"/runs/{question.run_id}/questions/{question.question_id}/answer"
    body = {"answer": "Use A", "expected_version": question.version}
    assert call(api, idp, "POST", path, json=body).status_code == 200
    refused = choose(api, token(question), 1)
    assert refused.status_code == 409
    assert stored(cloud, question).answer == "Use A"


def test_the_choice_that_stops_the_task_reports_it(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle), choices=("Use A", "Stop this task"))
    assert choose(api, token(question), 1).json() == {"answer": "Stop this task", "drops": True}


def test_an_expired_link_is_refused_and_leaves_the_question_open(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    late = token(question, hours=0)
    for refused in (get(api, late), choose(api, late, 0)):
        assert refused.status_code == 410
        assert refused.json()["error"]["code"] == "link_expired"
    assert stored(cloud, question).pending


def test_a_budget_question_is_never_answered_by_a_link(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(
        cloud, make_run(api, idp, bundle), kind=QuestionKind.BUDGET, choices=("Approve", "Decline")
    )
    for refused in (get(api, token(question)), choose(api, token(question), 0)):
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "needs_login"
    assert stored(cloud, question).pending


REFUSED = [
    ("scope approval", QuestionKind.SCOPE, ("Approve", "Decline"), Asker.CONTROLLER),
    ("worker scope", QuestionKind.SCOPE, ("Use A", "Use B"), Asker.WORKER),
    (
        "split plan",
        QuestionKind.OTHER,
        ("Run the plan", "Run the task as written"),
        Asker.CONTROLLER,
    ),
    ("worker offering the plan", QuestionKind.OTHER, ("Run the plan", "No"), Asker.WORKER),
    ("worker labelled budget", QuestionKind.BUDGET, ("Use A", "Use B"), Asker.WORKER),
    ("only stop", QuestionKind.CONFLICT, ("Stop this task",), Asker.WORKER),
]


@pytest.mark.parametrize(("name", "kind", "choices", "by"), REFUSED, ids=[r[0] for r in REFUSED])
def test_a_question_that_could_spend_beyond_an_attempt_needs_the_dashboard(
    api: str,
    idp: FakeIdp,
    bundle: Bundle,
    cloud: Backend,
    name: str,
    kind: QuestionKind,
    choices: tuple[str, ...],
    by: Asker,
) -> None:
    question = ask(cloud, make_run(api, idp, bundle), kind=kind, choices=choices, by=by)
    for refused in (get(api, token(question)), choose(api, token(question), 0)):
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "needs_login"
    assert stored(cloud, question).pending


@pytest.mark.parametrize("kind", [QuestionKind.STUCK, QuestionKind.OTHER])
def test_the_controllers_try_again_may_be_answered_by_a_link(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, kind: QuestionKind
) -> None:
    question = ask(
        cloud,
        make_run(api, idp, bundle),
        kind=kind,
        choices=("Try again", "Stop this task"),
        by=Asker.CONTROLLER,
    )
    assert choose(api, token(question), 0).json() == {"answer": "Try again", "drops": False}
    assert stored(cloud, question).answer == "Try again"


def test_a_workers_try_again_is_stored_as_the_plain_label_and_resumes_like_any_answer(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle), choices=("Try again", "Stop this task"))
    assert choose(api, token(question), 0).json() == {"answer": "Try again", "drops": False}
    given = stored(cloud, question)
    assert given.answer == "Try again"
    assert not given.pending
    assert given.answered_by is not None
    assert given.answered_by.kind is ActorKind.LINK


def test_two_posts_at_once_answer_the_question_exactly_once(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    link = token(question)
    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(lambda index: choose(api, link, index % 2).status_code, range(8)))
    assert codes.count(200) == 1
    assert set(codes) <= {200, 409}
    given = stored(cloud, question)
    assert given.answer in ("Use A", "Use B")
    assert given.answered_by is not None
    assert given.version == question.version + 1


def test_a_question_without_choices_needs_the_dashboard(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle), choices=())
    assert get(api, token(question)).status_code == 403
    assert stored(cloud, question).pending


def test_a_question_that_moved_since_the_notice_is_refused(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    stale = token(question, version=question.version + 1)
    for refused in (get(api, stale), choose(api, stale, 0)):
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "question_changed"
    assert stored(cloud, question).pending


def test_a_tampered_or_foreign_token_opens_nothing(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    good = token(question)
    head, body, mac = good.split(".")
    forged = [
        f"{head}.{body}.{mac[:-2]}AA",
        f"{head}.{token(question, hours=999).split('.')[1]}.{mac}",
        token(question, key="another-key-0123456789abcdef0123456789"),
        "v1.x.y",
        "not-a-token",
    ]
    for text in forged:
        for refused in (get(api, text), choose(api, text, 0)):
            assert refused.status_code == 404
            assert refused.json()["error"]["code"] == "unknown_link"
    assert stored(cloud, question).pending


def test_a_choice_outside_the_list_is_refused(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    for number in (2, -1):
        assert choose(api, token(question), number).status_code == 422
    for index in ("0", 0.5, None):
        assert choose(api, token(question), index).status_code == 400
    assert stored(cloud, question).pending


def test_without_a_key_no_link_opens(
    idp: FakeIdp, bundle: Bundle, cloud: Backend, api: str
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    with serve(make_app(cloud, idp)) as bare:
        assert get(bare, token(question)).status_code == 404
        assert choose(bare, token(question), 0).status_code == 404
    assert stored(cloud, question).pending


def test_nothing_else_is_reachable_without_a_login(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    question = ask(cloud, make_run(api, idp, bundle))
    link = token(question)
    assert httpx2.get(f"{api}/questions", timeout=20).status_code == 401
    for method in ("PUT", "DELETE", "PATCH"):
        for suffix in ("", "/choose"):
            assert httpx2.request(method, f"{api}/a/{link}{suffix}", timeout=20).status_code == 401
    assert httpx2.head(f"{api}/a/{link}", timeout=20).status_code == 401
    assert httpx2.get(f"{api}/a/..%2fquestions", timeout=20).status_code == 401
    assert httpx2.get(f"{api}/a/{link}/choose", timeout=20).status_code == 401
    assert httpx2.post(f"{api}/a/{link}", json={"choice_index": 0}, timeout=20).status_code == 401
    path = f"{api}/runs/{question.run_id}/questions/{question.question_id}/answer"
    body = {"answer": "Use A", "expected_version": 0}
    assert httpx2.post(path, json=body, timeout=20).status_code == 401
    assert stored(cloud, question).pending

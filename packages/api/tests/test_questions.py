import logging
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import EndpointConnectionError
from idp_fixture import SUB, FakeIdp

from api_server import READ_ONLY, WRITE_ONLY, access_token, call, queue_upload
from bundle_fixture import Bundle
from records_fixture import T0, damage, damage_run
from relay_domain.questions import (
    LEGACY_DROP,
    STOP,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    raised,
)
from relay_store.backend import Backend
from relay_store.dynamo import DynamoRecords
from relay_store.summary import refresh

pytestmark = pytest.mark.docker


def make_run(api: str, idp: FakeIdp, bundle: Bundle, key: str = "k") -> str:
    return str(queue_upload(api, idp, key, bundle).json()["run"]["run_id"])


def ask(
    cloud: Backend,
    run_id: str,
    text: str = "Which wins?",
    minutes: int = 0,
    position: int = 1,
    by: Asker = Asker.WORKER,
    choices: tuple[str, ...] = ("A", "B"),
    kind: QuestionKind = QuestionKind.CONFLICT,
) -> Question:
    question = raised(
        AskedQuestion(kind=kind, text=text, choices=choices),
        run_id=run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=position,
        asked_by=by,
        at=T0 + timedelta(minutes=minutes),
    )
    cloud.records.ask([question])
    return question


def answer(
    api: str, idp: FakeIdp, run_id: str, question: Question, text: Any = "A", version: Any = None
) -> Any:
    body = {"answer": text, "expected_version": question.version if version is None else version}
    path = f"/runs/{run_id}/questions/{question.question_id}/answer"
    return call(api, idp, "POST", path, json=body)


def test_pending_questions_span_runs_oldest_first_beside_their_run(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    first, second = make_run(api, idp, bundle, "a"), make_run(api, idp, bundle, "b")
    late = ask(cloud, first, "late", minutes=9)
    early = ask(cloud, second, "early", minutes=1)
    done = ask(cloud, second, "done", minutes=2, position=2)
    assert answer(api, idp, second, done).status_code == 200

    body = call(api, idp, "GET", "/questions").json()
    assert body["next"] is None
    assert body["damaged"] == []
    assert [item["question"] for item in body["items"]] == [
        early.model_dump(mode="json"),
        late.model_dump(mode="json"),
    ]
    run = cloud.records.run(second)
    assert body["items"][0]["run"] == {
        "run_id": second,
        "project_id": run.project_id,
        "state": run.state.value,
    }


def test_the_run_fields_of_a_page_are_one_batched_read(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(cloud.records, DynamoRecords)
    runs = [make_run(api, idp, bundle, f"k{n}") for n in range(3)]
    for number, run_id in enumerate(runs):
        ask(cloud, run_id, minutes=number)
        ask(cloud, run_id, minutes=number, position=2)
    client = cloud.records.client
    reads: list[str] = []

    def watched(name: str, real: Any) -> Any:
        def read(**request: Any) -> Any:
            reads.append(name)
            return real(**request)

        return read

    monkeypatch.setattr(client, "batch_get_item", watched("batch", client.batch_get_item))
    monkeypatch.setattr(client, "get_item", watched("get", client.get_item))
    body = call(api, idp, "GET", "/questions").json()
    assert len(body["items"]) == 6
    assert reads == ["batch"]


def test_pages_follow_next_and_a_forged_cursor_is_a_400(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    for position in range(1, 6):
        ask(cloud, run_id, f"q{position}", minutes=position, position=position)
    seen: list[str] = []
    cursor: str | None = None
    while True:
        query = "?limit=2" + (f"&before={cursor}" if cursor else "")
        page = call(api, idp, "GET", "/questions" + query).json()
        assert len(page["items"]) <= 2
        seen += [item["question"]["text"] for item in page["items"]]
        cursor = page["next"]
        if cursor is None:
            break
    assert seen == ["q1", "q2", "q3", "q4", "q5"]
    forged = call(api, idp, "GET", "/questions?before=nonsense")
    assert forged.status_code == 400
    assert forged.json()["error"]["code"] == "malformed_request"
    for limit in ("0", "201", "x"):
        assert call(api, idp, "GET", f"/questions?limit={limit}").status_code == 400


def test_nothing_waiting_is_an_empty_page(api: str, idp: FakeIdp) -> None:
    body = call(api, idp, "GET", "/questions").json()
    assert body == {"items": [], "next": None, "damaged": []}


def test_a_question_that_cannot_be_read_is_named_not_listed(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    good = ask(cloud, run_id, "fine", minutes=1)
    bad = ask(cloud, run_id, "broken", minutes=2, position=2)
    damage(cloud.records, bad)
    expected = [{"run_id": run_id, "question_id": bad.question_id}]

    pending = call(api, idp, "GET", "/questions").json()
    assert [item["question"]["question_id"] for item in pending["items"]] == [good.question_id]
    assert pending["damaged"] == expected
    listed = call(api, idp, "GET", f"/runs/{run_id}/questions").json()
    assert [q["question_id"] for q in listed["items"]] == [good.question_id]
    assert listed["damaged"] == expected
    detail = call(api, idp, "GET", f"/runs/{run_id}").json()
    assert [q["question_id"] for q in detail["questions"]] == [good.question_id]
    assert detail["damaged"] == expected


def test_a_runs_questions_include_the_answered_ones_oldest_first(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    later = ask(cloud, run_id, "later", minutes=5, position=2)
    first = ask(cloud, run_id, "first", minutes=1)
    assert answer(api, idp, run_id, first, "A").status_code == 200

    items = call(api, idp, "GET", f"/runs/{run_id}/questions").json()["items"]
    assert [(q["question_id"], q["state"]) for q in items] == [
        (first.question_id, "answered"),
        (later.question_id, "pending"),
    ]
    assert items[0]["answered_by"] == {"kind": "owner", "id": SUB}
    detail = call(api, idp, "GET", f"/runs/{run_id}").json()
    assert detail["questions"] == items
    assert detail["damaged"] == []


def test_a_run_that_asked_nothing_and_an_unknown_run(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    run_id = make_run(api, idp, bundle)
    assert call(api, idp, "GET", f"/runs/{run_id}/questions").json() == {"items": [], "damaged": []}
    missing = call(api, idp, "GET", "/runs/0194f5a0-0000-7000-8000-000000000009/questions")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "unknown_run"
    assert call(api, idp, "GET", "/runs/not-a-run/questions").status_code == 404


def test_an_answer_is_stored_as_given_by_the_owner_and_refreshes_the_summary(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id)
    assert refresh(cloud.records, cloud.evidence, run_id) is None
    before = cloud.records.summaries([run_id])[run_id]
    assert before.blocker is not None
    assert "1 question waits" in before.blocker

    text = '<b>Use A</b>\n  and keep   the é and 日本 and "quotes" & more'
    response = answer(api, idp, run_id, asked, text)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"question", "drops"}
    assert body["drops"] is False
    stored = cloud.records.questions(run_id)[0]
    assert body["question"] == stored.model_dump(mode="json")
    assert (stored.answer, stored.state.value, stored.version) == (text, "answered", 1)
    assert stored.answered_by is not None
    assert (stored.answered_by.kind.value, stored.answered_by.id) == ("owner", SUB)
    after = cloud.records.summaries([run_id])[run_id]
    assert after.blocker is None
    assert after.updated_at >= before.updated_at
    assert cloud.records.run(run_id).state.value == "queued"


def test_only_the_exact_stop_choice_drops_the_task_and_the_old_one_on_the_controllers(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    stuck = ask(
        cloud,
        run_id,
        by=Asker.CONTROLLER,
        kind=QuestionKind.STUCK,
        choices=("Try again", STOP),
        position=1,
    )
    near = ask(cloud, run_id, by=Asker.CONTROLLER, kind=QuestionKind.STUCK, position=2)
    worker = ask(cloud, run_id, choices=(LEGACY_DROP, "Go on"), position=3)
    assert answer(api, idp, run_id, near, "stop this task").json()["drops"] is False
    assert answer(api, idp, run_id, worker, LEGACY_DROP).json()["drops"] is False
    again = answer(api, idp, run_id, stuck, "Try again").json()
    assert again["drops"] is False


def test_the_stop_choice_answered_on_a_question_says_so(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    stuck = ask(
        cloud, run_id, by=Asker.CONTROLLER, kind=QuestionKind.STUCK, choices=("Try again", STOP)
    )
    response = answer(api, idp, run_id, stuck, STOP)
    assert response.status_code == 200
    assert response.json()["drops"] is True
    assert cloud.records.questions(run_id)[0].answer == STOP


def test_every_refusal_stores_nothing(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id)
    path = f"/runs/{run_id}/questions/{asked.question_id}/answer"

    def refused(status: int, code: str, response: Any) -> None:
        assert (response.status_code, response.json()["error"]["code"]) == (status, code)
        assert cloud.records.questions(run_id) == (asked,)

    refused(
        404,
        "unknown_run",
        call(
            api,
            idp,
            "POST",
            "/runs/0194f5a0-0000-7000-8000-000000000009/questions/x/answer",
            json={"answer": "A", "expected_version": 0},
        ),
    )
    refused(
        404,
        "unknown_question",
        answer(api, idp, run_id, asked.model_copy(update={"question_id": "nope"})),
    )
    refused(409, "stale_version", answer(api, idp, run_id, asked, "A", version=4))
    for bad in ("", "   ", "x" * 2001, 7, None, ["A"], {"a": 1}, True):
        refused(422, "invalid_answer", answer(api, idp, run_id, asked, bad))
    bodies: list[Any] = [
        {"answer": "A"},
        {"expected_version": 0},
        {"answer": "A", "expected_version": "0"},
        {"answer": "A", "expected_version": -1},
        {"answer": "A", "expected_version": 0.5},
        {"answer": "A", "expected_version": True},
        {"answer": "A", "expected_version": 0, "by": "someone"},
        [],
    ]
    for body in bodies:
        refused(400, "malformed_request", call(api, idp, "POST", path, json=body))
    refused(400, "malformed_request", call(api, idp, "POST", path, content=b"{not json"))


def test_2000_characters_are_accepted_and_the_first_answer_stands(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id)
    assert answer(api, idp, run_id, asked, "é" * 2000).status_code == 200
    second = answer(api, idp, run_id, asked, "B")
    assert (second.status_code, second.json()["error"]["code"]) == (409, "already_answered")
    assert cloud.records.questions(run_id)[0].answer == "é" * 2000


def test_a_token_without_the_write_scope_cannot_answer_and_one_without_read_cannot_list(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id)
    path = f"/runs/{run_id}/questions/{asked.question_id}/answer"
    body = {"answer": "A", "expected_version": 0}
    read_only = call(api, idp, "POST", path, json=body, token=access_token(idp, READ_ONLY))
    assert read_only.status_code == 403
    assert cloud.records.questions(run_id) == (asked,)
    for route in ("/questions", f"/runs/{run_id}/questions"):
        assert call(api, idp, "GET", route, token=access_token(idp, WRITE_ONLY)).status_code == 403
        assert call(api, idp, "GET", route, token=access_token(idp, READ_ONLY)).status_code == 200
    assert call(api, idp, "POST", path, json=body, token="garbage").status_code == 401


def test_an_unavailable_store_is_a_503_and_an_answer_is_not_stored(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(cloud.records, DynamoRecords)
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id)
    client = cloud.records.client

    def unreachable(**request: Any) -> Any:
        raise EndpointConnectionError(endpoint_url="http://relay-secret-host:1")

    with monkeypatch.context() as patch:
        patch.setattr(client, "get_item", unreachable)
        patch.setattr(client, "batch_get_item", unreachable)
        patch.setattr(client, "query", unreachable)
        attempts = [
            answer(api, idp, run_id, asked, "A"),
            call(api, idp, "GET", f"/runs/{run_id}/questions"),
            call(api, idp, "GET", "/questions"),
        ]
    for response in attempts:
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "store_unavailable"
        assert "Retry-After" in response.headers
        assert "secret" not in response.text
    assert cloud.records.questions(run_id) == (asked,)
    assert answer(api, idp, run_id, asked, "A").status_code == 200


def test_a_summary_that_cannot_be_saved_does_not_undo_the_answer(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id)

    def broken(summary: Any) -> None:
        raise RuntimeError("the table is gone")

    monkeypatch.setattr(cloud.records, "save_summary", broken)
    response = answer(api, idp, run_id, asked, "A")
    assert response.status_code == 200
    assert response.json()["question"]["answer"] == "A"
    assert cloud.records.questions(run_id)[0].answer == "A"


def test_question_text_and_answers_are_never_logged(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id, "the-secret-question")
    with caplog.at_level(logging.DEBUG, logger="relay_api"):
        answer(api, idp, run_id, asked, "the-secret-answer")
        answer(api, idp, run_id, asked, "the-second-secret")
        call(api, idp, "GET", "/questions")
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("relay_api")]
    assert "secret" not in " ".join(ours)


def test_a_question_whose_run_does_not_load_is_named_and_an_empty_page_still_has_next(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    broken, sound = make_run(api, idp, bundle, "a"), make_run(api, idp, bundle, "b")
    lost = ask(cloud, broken, "orphan", minutes=1)
    kept = ask(cloud, sound, "kept", minutes=2)
    damage_run(cloud.records, broken)

    first = call(api, idp, "GET", "/questions?limit=1").json()
    assert first["items"] == []
    assert first["next"] is not None
    assert first["damaged"] == [{"run_id": broken, "question_id": lost.question_id}]
    second = call(api, idp, "GET", f"/questions?limit=1&before={first['next']}").json()
    assert [item["question"]["question_id"] for item in second["items"]] == [kept.question_id]
    assert second["next"] is None


def test_a_question_whose_run_is_gone_is_named_too(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    lost = ask(cloud, run_id)
    records = cloud.records
    assert isinstance(records, DynamoRecords)
    records.client.delete_item(
        TableName=records.table_name, Key={"pk": {"S": f"RUN#{run_id}"}, "sk": {"S": "RUN"}}
    )
    body = call(api, idp, "GET", "/questions").json()
    assert body["items"] == []
    assert body["damaged"] == [{"run_id": run_id, "question_id": lost.question_id}]


def test_answering_a_damaged_question_is_a_409_that_names_no_text(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    asked = ask(cloud, run_id, "secret wording")
    damage(cloud.records, asked)
    response = answer(api, idp, run_id, asked, "A")
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "damaged_question"
    assert "secret wording" not in response.text
    assert asked.question_id not in error["message"]
    assert cloud.records.damaged_questions(run_id) == (asked.question_id,)


@pytest.mark.parametrize("question_id", ["a%00b", "a%5Cb", "UPPER-1-1", "x" * 81, "%C3%A9"])
def test_an_id_no_question_can_have_is_unknown_not_a_500(
    api: str, idp: FakeIdp, bundle: Bundle, question_id: str
) -> None:
    run_id = make_run(api, idp, bundle)
    response = call(
        api,
        idp,
        "POST",
        f"/runs/{run_id}/questions/{question_id}/answer",
        json={"answer": "A", "expected_version": 0},
    )
    assert (response.status_code, response.json()["error"]["code"]) == (404, "unknown_question")

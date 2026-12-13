"""The link the controller puts in a notice is the one the API answers, with no fake between."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx2
import pytest
from idp_fixture import FakeIdp

from api_server import make_app, queue_upload, serve
from bundle_fixture import Bundle
from relay_api import answer_links
from relay_controller import detecting
from relay_controller.channels import PushoverChannel
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import RunState
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

KEY = "answer-link-key-for-tests-0123456789abcdef"
ASKED = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DASHBOARD = "https://dash.example.net"
CUTOVER = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def api(cloud: Backend, idp: FakeIdp) -> Iterator[str]:
    with serve(make_app(cloud, idp, answer_key=lambda: KEY)) as url:
        yield url


def notified(cloud: Backend, run_id: str, kind: QuestionKind) -> str:
    """The path of the link a Pushover notice carries for a question the store holds."""
    question = raised(
        AskedQuestion(kind=kind, text="Which wins?", choices=("Use A", "Use B")),
        run_id=run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=1,
        asked_by=Asker.WORKER,
        at=ASKED,
    )
    cloud.records.ask([question])
    run = cloud.records.run(run_id).model_copy(update={"state": RunState.NEEDS_INPUT})
    pending = list(cloud.records.questions(run_id))
    (message,) = detecting.questions(run, run.project_id, pending, CUTOVER)
    sent: list[dict[str, str]] = []

    def post(url: str, data: Any, timeout: float, stop: Any) -> httpx2.Response:
        sent.append(dict(data))
        return httpx2.Response(200, json={"status": 1})

    PushoverChannel("t", "u", dashboard=DASHBOARD, answer_key=KEY, post=post).send(message)
    return urlsplit(sent[0]["url"]).path


def test_the_link_in_a_notice_opens_and_answers_its_question_once(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(answer_links, "_now", lambda: ASKED.replace(hour=13))
    run_id = str(queue_upload(api, idp, "k", bundle).json()["run"]["run_id"])
    path = notified(cloud, run_id, QuestionKind.CONFLICT)
    assert path.startswith("/a/")

    shown = httpx2.get(api + path, timeout=20)
    assert shown.status_code == 200
    assert shown.json()["question"]["choices"] == ["Use A", "Use B"]
    assert (
        httpx2.post(api + path + "/choose", json={"choice_index": 0}, timeout=20).status_code == 200
    )
    assert (
        httpx2.post(api + path + "/choose", json={"choice_index": 1}, timeout=20).status_code == 409
    )
    (kept,) = cloud.records.questions(run_id)
    assert kept.answer == "Use A"


def test_a_budget_question_notice_does_not_carry_an_answering_link(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = str(queue_upload(api, idp, "k", bundle).json()["run"]["run_id"])
    assert notified(cloud, run_id, QuestionKind.BUDGET) == "/questions"

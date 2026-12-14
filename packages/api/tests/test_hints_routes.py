"""The hint route over both stores, through the real app and its guard."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from idp_fixture import SUB, FakeIdp
from local_api import local_api

from api_server import READ_ONLY, access_token, call, make_app, queue_upload, serve
from bundle_fixture import Bundle
from records_fixture import make_task, move
from relay_domain.hints import MAX_HINT
from relay_domain.states import TaskState
from relay_store.backend import Backend
from relay_store.local import LocalStore

TASK = "rust-implementation"
TEXT = "the lemma you need is Nat.add_comm"


class Served:
    def __init__(self, url: str, backend: Backend, store: LocalStore | None = None) -> None:
        self.url = url
        self.backend = backend
        self.store = store


@pytest.fixture(params=["file", "dynamodb"])
def served(request: pytest.FixtureRequest, idp: FakeIdp, tmp_path: Path) -> Iterator[Served]:
    if request.param == "file":
        with local_api(tmp_path / "store", idp) as (url, backend, store):
            yield Served(url, backend, store)
        return
    cloud: Backend = request.getfixturevalue("cloud")
    with serve(make_app(cloud, idp)) as url:
        yield Served(url, cloud)


@pytest.fixture
def run_id(served: Served, idp: FakeIdp, bundle: Bundle) -> str:
    if served.store is None:
        return str(queue_upload(served.url, idp, "k", bundle).json()["run"]["run_id"])
    queued = call(
        served.url,
        idp,
        "POST",
        "/runs",
        json={"content_sha256": bundle.store_in(served.store)},
        headers={"Idempotency-Key": "k"},
    )
    assert queued.status_code == 201, queued.text
    return str(queued.json()["run"]["run_id"])


def give(
    served: Served, idp: FakeIdp, run_id: str, text: Any = TEXT, task: str = TASK, **more: Any
) -> Any:
    path = f"/runs/{run_id}/tasks/{task}/hints"
    return call(served.url, idp, "POST", path, json={"text": text}, **more)


def code(response: Any, status: int) -> str:
    assert response.status_code == status, response.text
    return str(response.json()["error"]["code"])


def running(served: Served, run_id: str) -> None:
    records = served.backend.records
    move(records, move(records, make_task(records, run_id), TaskState.READY), TaskState.RUNNING)


def test_a_hint_to_a_running_task_is_stored_with_the_owner_and_shown_on_the_run(
    served: Served, idp: FakeIdp, run_id: str
) -> None:
    running(served, run_id)
    reply = give(served, idp, run_id)
    assert reply.status_code == 201, reply.text
    hint = reply.json()["hint"]
    assert (hint["text"], hint["task_id"], hint["delivered_to"]) == (TEXT, TASK, None)
    assert hint["given_by"] == {"kind": "owner", "id": SUB}
    (stored,) = served.backend.records.hints(run_id)
    assert stored.model_dump(mode="json") == hint
    shown = call(served.url, idp, "GET", f"/runs/{run_id}").json()
    assert shown["hints"] == [hint]


def test_a_run_with_no_hints_shows_an_empty_list(served: Served, idp: FakeIdp, run_id: str) -> None:
    assert call(served.url, idp, "GET", f"/runs/{run_id}").json()["hints"] == []


@pytest.mark.parametrize("state", [TaskState.FAILED, TaskState.CANCELLED])
def test_a_hint_to_a_finished_task_is_refused_with_the_reason(
    served: Served, idp: FakeIdp, run_id: str, state: TaskState
) -> None:
    running(served, run_id)
    (task,) = served.backend.records.tasks(run_id)
    move(served.backend.records, task, state)
    refused = give(served, idp, run_id)
    assert code(refused, 409) == "task_not_running"
    assert f"is {state.value}" in refused.json()["error"]["message"]
    assert served.backend.records.hints(run_id) == ()


@pytest.mark.parametrize(
    ("text", "status", "name"),
    [
        ("x" * (MAX_HINT + 1), 422, "hint_too_long"),
        ("token ghp_" + "a1b2c3d4e5f6" * 3, 422, "hint_has_credential"),
        ("  ", 422, "empty_hint"),
        (7, 422, "invalid_hint"),
    ],
)
def test_text_that_cannot_be_a_hint_is_refused(
    served: Served, idp: FakeIdp, run_id: str, text: Any, status: int, name: str
) -> None:
    running(served, run_id)
    assert code(give(served, idp, run_id, text), status) == name
    assert served.backend.records.hints(run_id) == ()


def test_a_hint_of_the_most_characters_is_kept(served: Served, idp: FakeIdp, run_id: str) -> None:
    assert give(served, idp, run_id, "y" * MAX_HINT).status_code == 201


def test_an_unknown_task_or_run_is_refused(served: Served, idp: FakeIdp, run_id: str) -> None:
    assert code(give(served, idp, run_id, task="nothing-here"), 404) == "unknown_task"
    unknown = "0194f5a0-0000-7000-8000-000000000009"
    assert code(give(served, idp, unknown), 404) == "unknown_run"


def test_the_route_needs_a_login_with_the_write_scope(
    served: Served, idp: FakeIdp, run_id: str
) -> None:
    running(served, run_id)
    assert code(give(served, idp, run_id, token="not-a-token"), 401)
    assert give(served, idp, run_id, token=access_token(idp, READ_ONLY)).status_code == 403
    bare = give(served, idp, run_id, headers={"Authorization": ""})
    assert bare.status_code == 401
    assert served.backend.records.hints(run_id) == ()

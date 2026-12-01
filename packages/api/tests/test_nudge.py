import logging
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.stub import Stubber
from idp_fixture import FakeIdp
from local_api import counting, local_api

from api_server import call
from bundle_fixture import Bundle
from records_fixture import T0, move, submit_run
from relay_api import nudge as nudge_module
from relay_api.nudge import FUNCTION, make_nudge
from relay_api.nudge import lambda_client as real_client
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.local import LocalStore

type Served = tuple[str, Backend, LocalStore, list[int]]


@pytest.fixture
def served(tmp_path: Path, idp: FakeIdp) -> Iterator[Served]:
    nudge, calls = counting()
    with local_api(tmp_path / "store", idp, nudge) as (url, backend, store):
        yield url, backend, store, calls


def queued_run(store: LocalStore, bundle: Bundle, key: str = "k") -> str:
    return submit_run(store, bundle, key)


def asked(store: LocalStore, run_id: str) -> Question:
    question = raised(
        AskedQuestion(kind=QuestionKind.CONFLICT, text="Which wins?", choices=("A", "B")),
        run_id=run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=1,
        asked_by=Asker.WORKER,
        at=T0 + timedelta(minutes=1),
    )
    store.ask([question])
    return question


def publishing(store: LocalStore, run_id: str) -> int:
    run = store.run(run_id)
    for target in (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING):
        run = move(store, run, target)
    return run.version


def test_a_queued_run_nudges_once_and_a_refused_one_never(
    served: Served, idp: FakeIdp, bundle: Bundle
) -> None:
    api, _, store, calls = served
    sha = bundle.store_in(store)
    refused = call(
        api,
        idp,
        "POST",
        "/runs",
        json={"content_sha256": "0" * 64},
        headers={"Idempotency-Key": "a"},
    )
    assert refused.status_code >= 400
    assert calls == []

    queued = call(
        api, idp, "POST", "/runs", json={"content_sha256": sha}, headers={"Idempotency-Key": "k"}
    )
    assert (queued.status_code, queued.json()["created"]) == (201, True)
    assert calls == [1]

    other = Bundle()
    other.files["brief.md"] = b"# Goal\n\nSomething else.\n"
    conflict = call(
        api,
        idp,
        "POST",
        "/runs",
        json={"content_sha256": other.store_in(store)},
        headers={"Idempotency-Key": "k"},
    )
    assert conflict.status_code == 409
    assert calls == [1]


def test_an_answer_nudges_once_and_a_refused_one_never(
    served: Served, idp: FakeIdp, bundle: Bundle
) -> None:
    api, _, store, calls = served
    run_id = queued_run(store, bundle)
    question = asked(store, run_id)
    path = f"/runs/{run_id}/questions/{question.question_id}/answer"

    stale = call(api, idp, "POST", path, json={"answer": "A", "expected_version": 99})
    wrong = call(api, idp, "POST", path, json={"answer": 7, "expected_version": question.version})
    assert (stale.status_code, wrong.status_code) == (409, 422)
    assert calls == []

    given = call(api, idp, "POST", path, json={"answer": "A", "expected_version": question.version})
    assert given.status_code == 200, given.text
    assert calls == [1]


@pytest.mark.parametrize("action", ["resume", "cancel"])
def test_resuming_or_cancelling_a_run_nudges_once_and_an_unknown_run_never(
    served: Served, idp: FakeIdp, bundle: Bundle, action: str
) -> None:
    api, _, store, calls = served
    run_id = queued_run(store, bundle)
    move(store, store.run(run_id), RunState.PAUSED)
    unknown = call(api, idp, "POST", f"/runs/0194f5a0-0000-7000-8000-000000000009/{action}")
    assert unknown.status_code == 404
    assert calls == []

    done = call(api, idp, "POST", f"/runs/{run_id}/{action}")
    assert done.status_code == 202, done.text
    assert calls == [1]


def test_pausing_a_run_or_the_store_never_nudges(
    served: Served, idp: FakeIdp, bundle: Bundle
) -> None:
    api, _, store, calls = served
    run_id = queued_run(store, bundle)
    assert call(api, idp, "POST", f"/runs/{run_id}/pause").status_code == 202
    assert call(api, idp, "POST", "/control/pause").status_code == 202
    assert calls == []


def test_a_request_that_changes_nothing_never_nudges(
    served: Served, idp: FakeIdp, bundle: Bundle
) -> None:
    api, _, store, calls = served
    run_id = queued_run(store, bundle)
    assert call(api, idp, "POST", f"/runs/{run_id}/cancel").status_code == 202
    assert calls == [1]
    assert call(api, idp, "POST", f"/runs/{run_id}/cancel").status_code == 200
    assert call(api, idp, "POST", "/control/resume").status_code == 200
    assert calls == [1]


def test_a_replayed_submit_never_nudges_again(served: Served, idp: FakeIdp, bundle: Bundle) -> None:
    api, _, store, calls = served
    sha = bundle.store_in(store)
    body, key = {"content_sha256": sha}, {"Idempotency-Key": "k"}
    assert call(api, idp, "POST", "/runs", json=body, headers=key).status_code == 201
    assert call(api, idp, "POST", "/runs", json=body, headers=key).status_code == 200
    assert calls == [1]


def test_a_repeated_publish_request_never_nudges_again(
    served: Served, idp: FakeIdp, bundle: Bundle
) -> None:
    api, _, store, calls = served
    run_id = queued_run(store, bundle)
    version = publishing(store, run_id)
    path = f"/runs/{run_id}/publish"
    assert call(api, idp, "POST", path, json={"expected_version": version}).status_code == 202
    assert call(api, idp, "POST", path, json={"expected_version": version}).status_code == 200
    assert calls == [1]


def test_a_client_that_cannot_be_built_does_not_stop_the_app_or_the_write(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> None:
        raise ValueError("no region")

    monkeypatch.setattr(nudge_module, "lambda_client", broken)
    nudge = make_nudge({FUNCTION: "starter"})
    with local_api(tmp_path / "store", idp, nudge) as (api, _, store):
        sha = bundle.store_in(store)
        sent = call(
            api,
            idp,
            "POST",
            "/runs",
            json={"content_sha256": sha},
            headers={"Idempotency-Key": "k"},
        )
        assert (sent.status_code, sent.json()["created"]) == (201, True)
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "could not nudge the starter: ValueError"
    ]


def test_resuming_the_store_nudges_once(served: Served, idp: FakeIdp) -> None:
    api, _, _, calls = served
    assert call(api, idp, "POST", "/control/pause").status_code == 202
    assert call(api, idp, "POST", "/control/resume").status_code == 202
    assert calls == [1]


def test_a_publish_request_nudges_once_and_a_refused_one_never(
    served: Served, idp: FakeIdp, bundle: Bundle
) -> None:
    api, _, store, calls = served
    run_id = queued_run(store, bundle)
    version = publishing(store, run_id)
    path = f"/runs/{run_id}/publish"

    stale = call(api, idp, "POST", path, json={"expected_version": version + 5})
    assert stale.status_code == 409
    assert calls == []

    asked_for = call(api, idp, "POST", path, json={"expected_version": version})
    assert asked_for.status_code == 202, asked_for.text
    assert calls == [1]


def test_reads_never_nudge(served: Served, idp: FakeIdp, bundle: Bundle) -> None:
    api, _, store, calls = served
    run_id = queued_run(store, bundle)
    for path in (
        "/runs",
        f"/runs/{run_id}/questions",
        "/questions",
        "/control",
        "/worker",
        "/budget",
    ):
        assert call(api, idp, "GET", path).status_code == 200, path
    assert calls == []


def failing(error: Exception) -> Any:
    class Client:
        def invoke(self, **_: Any) -> None:
            raise error

    return Client()


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "slow"}}, "Invoke"),
        ReadTimeoutError(endpoint_url="https://lambda.example"),
    ],
    ids=["client-error", "timeout"],
)
def test_a_failed_invoke_leaves_the_response_as_it_was(
    tmp_path: Path,
    idp: FakeIdp,
    bundle: Bundle,
    error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    nudge = make_nudge({FUNCTION: "starter"}, failing(error))
    outcomes: list[tuple[int, dict[str, Any]]] = []
    for name, chosen in (("plain", lambda: None), ("failing", nudge)):
        with local_api(tmp_path / name, idp, chosen) as (api, _, store):
            sha = bundle.store_in(store)
            response = call(
                api,
                idp,
                "POST",
                "/runs",
                json={"content_sha256": sha},
                headers={"Idempotency-Key": "k"},
            )
            body = response.json()
            body["run"] = {key: body["run"][key] for key in ("project_id", "state", "version")}
            outcomes.append((response.status_code, body))
    assert outcomes[0] == outcomes[1]
    assert outcomes[1][0] == 201
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage() for r in warnings] == [
        f"could not nudge the starter: {type(error).__name__}"
    ]


def lambda_client() -> Any:
    session = boto3.session.Session(
        aws_access_key_id="fakeaccesskey", aws_secret_access_key="fakesecretkey"
    )
    return session.client(
        "lambda", region_name="us-east-1", config=Config(retries={"max_attempts": 0})
    )


def test_the_invoke_matches_lambdas_model_through_a_stubbed_client() -> None:
    client = lambda_client()
    with Stubber(client) as stubber:
        stubber.add_response(
            "invoke",
            {"StatusCode": 202, "Payload": b""},
            {
                "FunctionName": "relay-lifecycle",
                "Qualifier": "live",
                "InvocationType": "Event",
                "Payload": b'{"source": "api"}',
            },
        )
        make_nudge({FUNCTION: "relay-lifecycle"}, client)()
        stubber.assert_no_pending_responses()


def test_a_stubbed_service_error_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    client = lambda_client()
    with Stubber(client) as stubber:
        stubber.add_client_error("invoke", "ResourceNotFoundException", http_status_code=404)
        make_nudge({FUNCTION: "relay-lifecycle"}, client)()
        stubber.assert_no_pending_responses()
    assert [r.getMessage() for r in caplog.records] == [
        "could not nudge the starter: ResourceNotFoundException"
    ]


def test_a_stubbed_client_behind_a_route_is_invoked_once_with_the_models_parameters(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle
) -> None:
    client = lambda_client()
    with Stubber(client) as stubber:
        stubber.add_response(
            "invoke",
            {"StatusCode": 202, "Payload": b""},
            {
                "FunctionName": "relay-lifecycle",
                "Qualifier": "live",
                "InvocationType": "Event",
                "Payload": b'{"source": "api"}',
            },
        )
        nudge = make_nudge({FUNCTION: "relay-lifecycle"}, client)
        with local_api(tmp_path / "store", idp, nudge) as (api, _, store):
            run_id = queued_run(store, bundle)
            assert call(api, idp, "POST", f"/runs/{run_id}/cancel").status_code == 202
        stubber.assert_no_pending_responses()


def test_without_the_variable_no_client_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("a client was built")

    monkeypatch.setattr(boto3.session, "Session", refuse)
    for environ in ({}, {FUNCTION: ""}):
        make_nudge(environ)()


def test_the_real_client_has_one_second_timeouts_and_no_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fakeaccesskey")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fakesecretkey")
    config = real_client().meta.config
    assert (config.connect_timeout, config.read_timeout) == (1, 1)
    assert config.retries["total_max_attempts"] == 1

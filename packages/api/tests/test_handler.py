import json
from pathlib import Path
from typing import Any

import pytest

import relay_api.handler as lambda_entry
from bundle_fixture import Bundle
from records_fixture import T0, move, submit_run
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker

CLAIMS = {
    "sub": "11111111-2222-3333-4444-555555555555",
    "iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
    "client_id": "cli-client-123",
    "token_use": "access",
    "scope": "relay-api/runs:read relay-api/runs:write",
    "exp": "1795762321",
}


def event(
    method: str,
    path: str,
    *,
    claims: dict[str, str] | None = CLAIMS,
    body: Any = None,
    query: str = "",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """An API Gateway HTTP API payload format 2.0 event, as the documentation shows it."""
    context: dict[str, Any] = {
        "accountId": "123456789012",
        "apiId": "api-id",
        "domainName": "id.execute-api.us-east-1.amazonaws.com",
        "domainPrefix": "id",
        "http": {
            "method": method,
            "path": path,
            "protocol": "HTTP/1.1",
            "sourceIp": "192.0.2.1",
            "userAgent": "agentctl",
        },
        "requestId": "id=",
        "routeKey": f"{method} /{{proxy+}}",
        "stage": "$default",
        "time": "27/Nov/2026:06:00:00 +0000",
        "timeEpoch": 1795759200000,
    }
    if claims is not None:
        context["authorizer"] = {"jwt": {"claims": claims, "scopes": None}}
    return {
        "version": "2.0",
        "routeKey": f"{method} /{{proxy+}}",
        "rawPath": path,
        "rawQueryString": query,
        "headers": {
            "accept": "application/json",
            "content-type": "application/json",
            "host": "id.execute-api.us-east-1.amazonaws.com",
            "authorization": "Bearer redacted",
            **(headers or {}),
        },
        "requestContext": context,
        "body": None if body is None else json.dumps(body),
        "pathParameters": {"proxy": path.lstrip("/")},
        "isBase64Encoded": False,
    }


@pytest.fixture
def lambda_environment(
    cloud: Backend,
    s3: S3Inputs,
    evidence_bucket: str,
    table: str,
    dynamodb_endpoint: str,
    s3_endpoint: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAY_TABLE_NAME", table)
    monkeypatch.setenv("RELAY_INPUTS_BUCKET", s3.bucket)
    monkeypatch.setenv("RELAY_EVIDENCE_BUCKET", evidence_bucket)
    monkeypatch.setenv("RELAY_WORK", str(tmp_path / "work"))
    monkeypatch.setenv("RELAY_AWS_ENDPOINT_DYNAMODB", dynamodb_endpoint)
    monkeypatch.setenv("RELAY_AWS_ENDPOINT_S3", s3_endpoint)
    monkeypatch.setattr(lambda_entry, "_adapter", None)


def test_a_get_event_with_claims_is_answered(lambda_environment: None) -> None:
    response = lambda_entry.handler(event("GET", "/health"), None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["version"]
    listing = lambda_entry.handler(event("GET", "/runs", query="limit=5"), None)
    assert json.loads(listing["body"]) == {"items": [], "next": None, "damaged": []}


def test_a_post_event_with_claims_opens_an_upload(lambda_environment: None) -> None:
    index = Bundle().index().model_dump(mode="json")
    response = lambda_entry.handler(event("POST", "/uploads", body={"index": index}), None)
    assert response["statusCode"] == 201
    opened = json.loads(response["body"])
    assert len(opened["files"]) == len(index["files"])
    assert opened["files"][0]["url"].startswith("http")


def test_a_publish_request_event_is_recorded_for_the_caller(
    lambda_environment: None, cloud: Backend
) -> None:
    run = cloud.records.run(submit_run(cloud.records, Bundle()))
    for target in (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING):
        run = move(cloud.records, run, target)
    path = f"/runs/{run.run_id}/publish"
    response = lambda_entry.handler(
        event("POST", path, body={"expected_version": run.version}), None
    )
    assert response["statusCode"] == 202
    request = json.loads(response["body"])["publish_request"]
    assert request["requested_by"] == {"kind": "owner", "id": CLAIMS["sub"]}
    stored = cloud.records.publish_request(run.run_id)
    assert stored is not None
    assert stored.model_dump(mode="json") == request
    stale = lambda_entry.handler(
        event("POST", path, body={"expected_version": run.version - 1}), None
    )
    assert stale["statusCode"] == 409
    assert json.loads(stale["body"])["error"]["code"] == "stale_version"


def test_a_question_is_listed_and_answered_through_the_handler(
    lambda_environment: None, cloud: Backend
) -> None:
    run_id = submit_run(cloud.records, Bundle())
    asked = raised(
        AskedQuestion(kind=QuestionKind.SCOPE, text="Go on?", choices=("Yes", "No")),
        run_id=run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=1,
        asked_by=Asker.WORKER,
        at=T0,
    )
    cloud.records.ask([asked])
    listed = json.loads(lambda_entry.handler(event("GET", "/questions"), None)["body"])
    assert [item["question"]["question_id"] for item in listed["items"]] == [asked.question_id]
    assert listed["items"][0]["run"]["run_id"] == run_id

    path = f"/runs/{run_id}/questions/{asked.question_id}/answer"
    response = lambda_entry.handler(
        event("POST", path, body={"answer": "Yes", "expected_version": 0}), None
    )
    assert response["statusCode"] == 200
    stored = cloud.records.questions(run_id)[0]
    assert (stored.answer, stored.answered_by) == (
        "Yes",
        Actor(kind=ActorKind.OWNER, id=CLAIMS["sub"]),
    )
    again = lambda_entry.handler(
        event("POST", path, body={"answer": "No", "expected_version": 0}), None
    )
    assert again["statusCode"] == 409
    assert json.loads(again["body"])["error"]["code"] == "already_answered"


def test_an_event_without_claims_is_a_500(
    lambda_environment: None, caplog: pytest.LogCaptureFixture
) -> None:
    response = lambda_entry.handler(event("GET", "/runs", claims=None), None)
    assert response["statusCode"] == 500
    assert json.loads(response["body"])["error"]["code"] == "internal_error"
    assert "without authorizer claims" in caplog.text


def test_health_is_answered_without_claims(lambda_environment: None) -> None:
    response = lambda_entry.handler(event("GET", "/health", claims=None), None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["version"]


def test_the_module_imports_without_any_environment() -> None:
    assert callable(lambda_entry.handler)


def test_a_runs_request_without_claims_is_a_500(lambda_environment: None) -> None:
    response = lambda_entry.handler(event("GET", "/runs", claims=None), None)
    assert response["statusCode"] == 500
    assert json.loads(response["body"])["error"]["code"] == "internal_error"


def test_an_unknown_path_without_claims_is_a_500_not_a_404(lambda_environment: None) -> None:
    response = lambda_entry.handler(event("GET", "/nowhere", claims=None), None)
    assert response["statusCode"] == 500
    wrong = lambda_entry.handler(event("PUT", "/health", claims=None), None)
    assert wrong["statusCode"] == 500


def test_an_unknown_path_with_claims_is_a_404(lambda_environment: None) -> None:
    response = lambda_entry.handler(event("GET", "/nowhere"), None)
    assert response["statusCode"] == 404


def test_an_invalid_month_limit_is_logged_once_and_reported_as_null(
    lambda_environment: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("RELAY_MONTH_LIMIT_USD", "lots")
    for _ in range(2):
        response = lambda_entry.handler(event("GET", "/budget"), None)
        assert response["statusCode"] == 200
        assert json.loads(response["body"])["limit_usd"] is None
    assert lambda_entry.handler(event("GET", "/health"), None)["statusCode"] == 200
    logged = [line for line in caplog.records if "RELAY_MONTH_LIMIT_USD" in line.getMessage()]
    assert len(logged) == 1
    assert logged[0].exc_info is None


def test_a_valid_month_limit_is_reported(
    lambda_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_MONTH_LIMIT_USD", "250")
    body = json.loads(lambda_entry.handler(event("GET", "/budget"), None)["body"])
    assert body["limit_usd"] == "250.00"

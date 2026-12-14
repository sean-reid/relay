import json
from typing import Any
from unittest.mock import create_autospec

import pytest
from mangum import Mangum

from relay_api.app import create_app
from relay_api.auth import from_gateway
from relay_store.control import ControlRecords
from relay_store.evidence import EvidenceStore
from relay_store.lifecycle import LifecycleRecords
from relay_store.notes import NoteRecords
from relay_store.records import Records
from relay_store.s3 import S3Inputs


def event(method: str, path: str, claims: dict[str, str] | None = None) -> dict[str, Any]:
    context: dict[str, Any] = {
        "http": {"method": method, "path": path, "protocol": "HTTP/1.1", "sourceIp": "192.0.2.1"},
        "routeKey": f"{method} {path}",
        "stage": "$default",
    }
    if claims is not None:
        context["authorizer"] = {"jwt": {"claims": claims, "scopes": None}}
    return {
        "version": "2.0",
        "routeKey": f"{method} {path}",
        "rawPath": path,
        "rawQueryString": "",
        "headers": {"host": "id.execute-api.us-east-1.amazonaws.com"},
        "requestContext": context,
        "isBase64Encoded": False,
    }


@pytest.fixture
def stores() -> dict[str, Any]:
    return {
        "records": create_autospec(Records, instance=True),
        "inputs": create_autospec(S3Inputs, instance=True),
        "evidence": create_autospec(EvidenceStore, instance=True),
        "control": create_autospec(ControlRecords, instance=True),
        "lifecycle": create_autospec(LifecycleRecords, instance=True),
        "notes": create_autospec(NoteRecords, instance=True),
    }


@pytest.fixture
def adapter(stores: dict[str, Any]) -> Any:
    app = create_app(
        stores["records"],
        stores["inputs"],
        stores["evidence"],
        stores["control"],
        stores["lifecycle"],
        stores["notes"],
        from_gateway,
        "1.2.3",
    )
    return Mangum(app, lifespan="off")


def test_health_without_claims_is_200_with_a_version_and_reads_no_store(
    adapter: Any, stores: dict[str, Any]
) -> None:
    response = adapter(event("GET", "/health"), None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"version": "1.2.3"}
    assert all(not store.method_calls for store in stores.values())


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/runs"), ("GET", "/budget"), ("PUT", "/health"), ("POST", "/health")],
)
def test_every_other_request_without_claims_is_refused_by_the_app(
    adapter: Any, stores: dict[str, Any], method: str, path: str
) -> None:
    response = adapter(event(method, path), None)
    assert response["statusCode"] == 500
    assert json.loads(response["body"])["error"]["code"] == "internal_error"
    assert all(not store.method_calls for store in stores.values())

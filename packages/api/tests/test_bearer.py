import httpx2
import pytest
from idp_fixture import CLIENT_ID, OTHER_KEY, FakeIdp, sign

from api_server import READ_ONLY, WRITE_ONLY, access_token, call, make_app, serve
from bundle_fixture import Bundle
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

INDEX = Bundle().index().model_dump(mode="json")


def refused(response: httpx2.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def test_a_request_without_a_token_is_401(api: str) -> None:
    refused(httpx2.get(api + "/health"), 401, "unauthorized")
    refused(
        httpx2.get(api + "/health", headers={"Authorization": "Basic abc"}), 401, "unauthorized"
    )


def test_a_token_signed_by_another_key_is_401(api: str, idp: FakeIdp) -> None:
    forged = sign(
        {
            "iss": idp.issuer,
            "sub": "x",
            "exp": int(idp.clock.seconds) + 3600,
            "token_use": "access",
            "client_id": CLIENT_ID,
            "scope": "relay-api/runs:read",
        },
        key=OTHER_KEY,
    )
    refused(call(api, idp, "GET", "/health", token=forged), 401, "unauthorized")


def test_an_expired_token_is_401_past_the_skew(api: str, idp: FakeIdp) -> None:
    token = access_token(idp)
    idp.clock.advance(3600 + 30)
    assert call(api, idp, "GET", "/health", token=token).status_code == 200
    idp.clock.advance(60)
    refused(call(api, idp, "GET", "/health", token=token), 401, "unauthorized")


def test_an_id_token_is_not_an_access_token(api: str, idp: FakeIdp) -> None:
    token = access_token(idp, token_use="id")
    refused(call(api, idp, "GET", "/health", token=token), 401, "unauthorized")


def test_a_token_from_another_client_is_401(api: str, idp: FakeIdp) -> None:
    token = access_token(idp, client_id="someone-else")
    refused(call(api, idp, "GET", "/health", token=token), 401, "unauthorized")


def test_a_read_token_reads_and_cannot_write(api: str, idp: FakeIdp) -> None:
    token = access_token(idp, READ_ONLY)
    assert call(api, idp, "GET", "/runs", token=token).status_code == 200
    refused(
        call(api, idp, "POST", "/uploads", token=token, json={"index": INDEX}), 403, "forbidden"
    )
    refused(call(api, idp, "DELETE", "/uploads/" + "0" * 32, token=token), 403, "forbidden")


def test_a_write_token_cannot_read(api: str, idp: FakeIdp) -> None:
    token = access_token(idp, WRITE_ONLY)
    assert call(api, idp, "POST", "/uploads", token=token, json={"index": INDEX}).status_code == 201
    refused(call(api, idp, "GET", "/runs", token=token), 403, "forbidden")


def test_a_second_client_is_allowed_when_listed(cloud: Backend, idp: FakeIdp) -> None:
    with serve(make_app(cloud, idp, (CLIENT_ID, "dashboard"))) as url:
        token = access_token(idp, client_id="dashboard")
        assert call(url, idp, "GET", "/health", token=token).status_code == 200

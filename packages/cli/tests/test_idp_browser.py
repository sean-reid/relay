"""The identity provider answers a browser: CORS on the token and revoke endpoints, and logout."""

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx2
from idp_fixture import CLIENT_ID, FakeIdp

ORIGIN = "http://localhost:5173"


def test_no_origin_is_allowed_until_one_is_listed() -> None:
    with FakeIdp() as idp:
        body = {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": "x"}
        shut = httpx2.post(idp.url + "/oauth2/token", data=body, headers={"Origin": ORIGIN})
        assert "access-control-allow-origin" not in shut.headers
        idp.allowed_origins = (ORIGIN,)
        open_ = httpx2.post(idp.url + "/oauth2/token", data=body, headers={"Origin": ORIGIN})
        assert open_.headers["access-control-allow-origin"] == ORIGIN
        other = httpx2.post(
            idp.url + "/oauth2/token", data=body, headers={"Origin": "http://evil.example"}
        )
        assert "access-control-allow-origin" not in other.headers


def test_a_preflight_to_the_token_and_revoke_endpoints_is_answered() -> None:
    with FakeIdp() as idp:
        idp.allowed_origins = (ORIGIN,)
        for path in ("/oauth2/token", "/oauth2/revoke"):
            answer = httpx2.options(idp.url + path, headers={"Origin": ORIGIN})
            assert answer.status_code == 204
            assert answer.headers["access-control-allow-origin"] == ORIGIN
            assert "POST" in answer.headers["access-control-allow-methods"]


def test_revoke_answers_a_browser_and_forgets_the_token() -> None:
    with FakeIdp() as idp:
        idp.allowed_origins = (ORIGIN,)
        idp.grant_refresh("r")
        answer = httpx2.post(
            idp.url + "/oauth2/revoke",
            data={"client_id": CLIENT_ID, "token": "r"},
            headers={"Origin": ORIGIN},
        )
        assert answer.status_code == 200
        assert answer.headers["access-control-allow-origin"] == ORIGIN
        assert idp.revoke_requests == [{"client_id": CLIENT_ID, "token": "r"}]


def scope_of(token: str) -> str:
    body = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    return str(claims["scope"])


def test_tokens_carry_the_scope_the_authorize_request_asked_for() -> None:
    with FakeIdp() as idp:
        verifier = "v" * 50
        digest = hashlib.sha256(verifier.encode()).digest()
        query = {
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": ORIGIN + "/",
            "scope": "openid email relay-api/runs:read",
            "state": "s",
            "nonce": "n",
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
        sent = httpx2.get(idp.url + "/oauth2/authorize", params=query, follow_redirects=False)
        code = parse_qs(urlsplit(sent.headers["location"]).query)["code"][0]
        form = {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": code,
            "redirect_uri": ORIGIN + "/",
            "code_verifier": verifier,
        }
        first = httpx2.post(idp.url + "/oauth2/token", data=form).json()
        assert scope_of(first["access_token"]) == query["scope"]
        refresh = {
            "grant_type": "refresh_token",
            "client_id": CLIENT_ID,
            "refresh_token": first["refresh_token"],
        }
        again = httpx2.post(idp.url + "/oauth2/token", data=refresh).json()
        assert scope_of(again["access_token"]) == query["scope"]
        assert "id_token" not in again


def test_logout_redirects_to_the_logout_uri_and_is_recorded() -> None:
    with FakeIdp() as idp:
        query = {"client_id": CLIENT_ID, "logout_uri": ORIGIN + "/"}
        answer = httpx2.get(idp.url + "/logout", params=query, follow_redirects=False)
        assert answer.status_code == 302
        assert answer.headers["location"] == ORIGIN + "/"
        assert idp.logouts == [query]
        refused = httpx2.get(idp.url + "/logout", params={"client_id": "other"})
        assert refused.status_code == 400

import asyncio
from collections.abc import Iterator

import httpx2
import pytest
from idp_fixture import FakeIdp
from starlette.types import Message, Receive, Scope, Send

from api_server import access_token, make_app, serve
from relay_api.auth import Principal
from relay_api.cors import Cors, OriginError, allow_origins, parse_origin
from relay_api.errors import ApiError
from relay_api.guard import Guard
from relay_api.main import main
from relay_store.backend import Backend

ORIGIN = "https://dashboard.example.com"


class Stub:
    def __init__(self) -> None:
        self.reached = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.reached += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def allow(request: object, scope: str) -> Principal:
    return Principal("someone")


def refuse(request: object, scope: str) -> Principal:
    raise ApiError(401, "unauthorized", "no")


def run(app: Cors, method: str, headers: dict[str, str]) -> tuple[int, dict[str, str]]:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "method": method,
        "path": "/runs",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "query_string": b"",
    }
    asyncio.run(app(scope, receive, send))
    start = sent[0]
    answered = {k.decode(): v.decode() for k, v in start["headers"]}
    return int(start["status"]), answered


def preflight(method: str = "GET", headers: str = "authorization") -> dict[str, str]:
    return {
        "Origin": ORIGIN,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": headers,
    }


def test_a_preflight_from_a_listed_origin_is_answered_without_a_token() -> None:
    inner = Stub()
    app = Cors(Guard(inner, refuse), [ORIGIN])
    status, headers = run(app, "OPTIONS", preflight("POST", "authorization, content-type"))
    assert status == 204
    assert inner.reached == 0
    assert headers["access-control-allow-origin"] == ORIGIN
    assert headers["access-control-allow-methods"] == "GET, POST, PUT, PATCH, DELETE, OPTIONS"
    assert headers["access-control-allow-headers"] == "authorization, content-type"
    assert headers["access-control-max-age"] == "3600"
    assert headers["vary"] == "Origin"


def test_a_preflight_asking_for_a_method_or_header_not_allowed_gets_no_grant() -> None:
    app = Cors(Guard(Stub(), refuse), [ORIGIN])
    for ask in (preflight("TRACE"), preflight("GET", "x-evil")):
        status, headers = run(app, "OPTIONS", ask)
        assert status == 204
        assert "access-control-allow-origin" not in headers


def test_an_origin_that_is_not_listed_gets_no_cors_and_still_meets_the_guard() -> None:
    inner = Stub()
    app = Cors(Guard(inner, refuse), [ORIGIN])
    for origin in ("https://evil.example.com", "https://dashboard.example.com:8443", ORIGIN + "."):
        status, headers = run(app, "OPTIONS", {**preflight(), "Origin": origin})
        assert status == 401
        assert "access-control-allow-origin" not in headers
        status, headers = run(app, "GET", {"Origin": origin})
        assert status == 401
        assert "access-control-allow-origin" not in headers
        assert headers["vary"] == "Origin"
    assert inner.reached == 0


def test_a_listed_origin_without_a_token_is_refused_and_can_read_the_refusal() -> None:
    inner = Stub()
    status, headers = run(Cors(Guard(inner, refuse), [ORIGIN]), "GET", {"Origin": ORIGIN})
    assert status == 401
    assert headers["access-control-allow-origin"] == ORIGIN
    assert headers["access-control-expose-headers"] == "retry-after"
    assert headers["vary"] == "Origin"
    assert inner.reached == 0


def test_a_listed_origin_with_a_token_reaches_the_app() -> None:
    inner = Stub()
    status, headers = run(Cors(Guard(inner, allow), [ORIGIN]), "GET", {"Origin": ORIGIN})
    assert status == 200
    assert inner.reached == 1
    assert headers["access-control-allow-origin"] == ORIGIN
    assert headers["vary"] == "Origin"


def test_a_request_without_an_origin_header_is_untouched() -> None:
    status, headers = run(Cors(Guard(Stub(), allow), [ORIGIN]), "GET", {})
    assert status == 200
    assert "access-control-allow-origin" not in headers
    assert headers["vary"] == "Origin"


def test_a_default_port_is_dropped_so_the_origin_matches_what_browsers_send() -> None:
    assert parse_origin("https://dashboard.example.com:443") == ORIGIN
    assert parse_origin("http://localhost:80") == "http://localhost"
    assert parse_origin("https://dashboard.example.com:8443") != ORIGIN
    inner = Stub()
    app = Cors(Guard(inner, allow), [parse_origin("https://dashboard.example.com:443")])
    status, headers = run(app, "GET", {"Origin": ORIGIN})
    assert status == 200
    assert headers["access-control-allow-origin"] == ORIGIN


def test_origins_are_exact() -> None:
    assert parse_origin("https://Dashboard.Example.com") == "https://dashboard.example.com"
    assert parse_origin("http://localhost:5173") == "http://localhost:5173"
    assert parse_origin("http://127.0.0.1:8080") == "http://127.0.0.1:8080"
    for bad in (
        "*",
        "https://*.example.com",
        "https://example.com/",
        "https://example.com/path",
        "https://example.com?x=1",
        "http://example.com",
        "ftp://example.com",
        "example.com",
        "https://user@example.com",
        "null",
    ):
        with pytest.raises(OriginError):
            parse_origin(bad)


def test_serving_refuses_a_wildcard_origin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RELAY_AUTH_ISSUER", "http://127.0.0.1:1/pool")
    monkeypatch.setenv("RELAY_API_CLIENT_IDS", "cli")
    assert main(["serve", "--allow-origin", "*"]) == 2
    assert "not an exact" in capsys.readouterr().err
    monkeypatch.setenv("RELAY_API_ALLOW_ORIGINS", "https://ok.example.com,https://x.example.com/p")
    assert main(["serve"]) == 2
    assert "more than a scheme" in capsys.readouterr().err


@pytest.fixture
def cors_api(cloud: Backend, idp: FakeIdp) -> Iterator[str]:
    app = make_app(cloud, idp)
    allow_origins(app, [ORIGIN])
    with serve(app) as url:
        yield url


@pytest.mark.docker
def test_over_the_real_app_a_preflight_needs_no_token_and_requests_still_authenticate(
    cors_api: str, idp: FakeIdp
) -> None:
    answered = httpx2.options(cors_api + "/runs", headers=preflight(), timeout=20)
    assert answered.status_code == 204
    assert answered.headers["access-control-allow-origin"] == ORIGIN

    bare = httpx2.get(cors_api + "/runs", headers={"Origin": ORIGIN}, timeout=20)
    plain = httpx2.get(cors_api + "/runs", timeout=20)
    assert bare.status_code == plain.status_code == 401
    assert bare.headers["access-control-allow-origin"] == ORIGIN

    token = access_token(idp)
    good = httpx2.get(
        cors_api + "/runs",
        headers={"Origin": ORIGIN, "Authorization": f"Bearer {token}"},
        timeout=20,
    )
    same = httpx2.get(cors_api + "/runs", headers={"Authorization": f"Bearer {token}"}, timeout=20)
    assert good.status_code == same.status_code == 200
    assert good.json() == same.json()
    assert good.headers["access-control-expose-headers"] == "retry-after"

    other = httpx2.get(
        cors_api + "/runs",
        headers={"Origin": "https://evil.example.com", "Authorization": f"Bearer {token}"},
        timeout=20,
    )
    assert other.status_code == 200
    assert "access-control-allow-origin" not in other.headers

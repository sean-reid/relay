import time

import pytest
from idp_fixture import FakeIdp

from relay_auth.netio import MAX_BODY_BYTES, TooLargeError, request, send

CHUNK = 65536


def jwks_url(idp: FakeIdp) -> str:
    return f"{idp.issuer}/.well-known/jwks.json"


def test_a_body_is_cut_off_at_the_cap_plus_one_chunk(idp: FakeIdp) -> None:
    idp.flood_jwks = 50_000_000
    with pytest.raises(TooLargeError) as caught:
        request("GET", jwks_url(idp))
    assert MAX_BODY_BYTES < caught.value.read <= MAX_BODY_BYTES + CHUNK


def test_a_small_cap_is_honoured(idp: FakeIdp) -> None:
    with pytest.raises(TooLargeError) as caught:
        request("GET", jwks_url(idp), limit=100)
    assert 100 < caught.value.read <= 100 + CHUNK


def test_a_slow_drip_is_cut_off_at_the_deadline(idp: FakeIdp) -> None:
    idp.drip_jwks = 0.1
    started = time.monotonic()
    with pytest.raises(ConnectionError, match=r"took longer than 0\.5s"):
        request("GET", jwks_url(idp), deadline=0.5)
    assert time.monotonic() - started < 4


def test_a_compressed_response_is_refused_before_it_is_expanded(idp: FakeIdp) -> None:
    idp.gzip_jwks = True
    with pytest.raises(ConnectionError, match="gzip encoded"):
        request("GET", jwks_url(idp))


def test_the_request_asks_for_no_compression(idp: FakeIdp) -> None:
    status, body = request("GET", jwks_url(idp))
    assert status == 200
    assert b'"keys"' in body


def test_send_returns_the_status_headers_and_body(idp: FakeIdp) -> None:
    reply = send("GET", jwks_url(idp), headers={"X-Test": "1"})
    assert reply.status == 200
    assert reply.headers["content-type"] == "application/json"
    assert b'"keys"' in reply.body

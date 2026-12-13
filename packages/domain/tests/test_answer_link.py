from datetime import UTC, datetime, timedelta

import pytest

from relay_domain.answer_link import Claims, ExpiredError, LinkError, link_path, mint, verify

KEY = b"k" * 32
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
CLAIMS = Claims("run-12345678", "api-1-1", 0, NOW + timedelta(hours=24))


def test_a_token_gives_back_what_it_binds() -> None:
    assert verify(KEY, mint(KEY, CLAIMS), NOW) == CLAIMS


def test_the_path_is_the_token_under_the_answer_prefix() -> None:
    assert link_path(KEY, CLAIMS) == f"/a/{mint(KEY, CLAIMS)}"


def test_a_token_is_urlsafe_and_short_enough_for_a_notice() -> None:
    token = mint(KEY, CLAIMS)
    assert token.isascii()
    assert "/" not in token
    assert len(token) < 200


def test_a_token_is_refused_at_its_expiry() -> None:
    token = mint(KEY, CLAIMS)
    assert verify(KEY, token, CLAIMS.expires_at - timedelta(seconds=1)) == CLAIMS
    with pytest.raises(ExpiredError):
        verify(KEY, token, CLAIMS.expires_at)


def test_another_key_is_refused() -> None:
    with pytest.raises(LinkError) as caught:
        verify(b"x" * 32, mint(KEY, CLAIMS), NOW)
    assert not isinstance(caught.value, ExpiredError)


def test_a_changed_claim_is_refused() -> None:
    version, body, mac = mint(KEY, CLAIMS).split(".")
    other = mint(KEY, Claims("run-12345678", "api-1-2", 0, CLAIMS.expires_at)).split(".")[1]
    for forged in (
        f"{version}.{other}.{mac}",
        f"{version}.{body}.{mac[:-2]}AA",
        f"v2.{body}.{mac}",
    ):
        with pytest.raises(LinkError):
            verify(KEY, forged, NOW)


@pytest.mark.parametrize("token", ["", "v1", "v1..", "v1.a.b", "a.b.c.d", "v1.é.é", "x" * 2000])
def test_garbage_is_refused(token: str) -> None:
    with pytest.raises(LinkError):
        verify(KEY, token, NOW)


def test_a_short_key_is_refused_for_signing_and_checking() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        mint(b"short", CLAIMS)
    with pytest.raises(ValueError, match="32 bytes"):
        verify(b"short", mint(KEY, CLAIMS), NOW)


def test_a_token_that_decodes_the_same_but_is_spelled_another_way_is_refused() -> None:
    import base64

    version, body, mac = mint(KEY, CLAIMS).split(".")
    last = mac[-1]
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    twins = [
        c
        for c in alphabet
        if c != last
        and base64.urlsafe_b64decode(mac[:-1] + c + "=") == base64.urlsafe_b64decode(mac + "=")
    ]
    assert twins
    with pytest.raises(LinkError):
        verify(KEY, f"{version}.{body}.{mac[:-1]}{twins[0]}", NOW)

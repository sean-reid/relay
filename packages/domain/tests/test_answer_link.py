from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from relay_domain.answer_link import (
    Claims,
    ExpiredError,
    LinkError,
    Option,
    link_path,
    mint,
    option_of,
    verify,
)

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


def option_claims(index: int = 1, choice: str = "Use B") -> Claims:
    return replace(CLAIMS, option=option_of(index, choice))


def test_an_option_token_gives_back_the_choice_it_binds() -> None:
    claims = option_claims()
    assert verify(KEY, mint(KEY, claims), NOW) == claims
    assert verify(KEY, mint(KEY, claims), NOW).option == option_of(1, "Use B")


def test_an_option_token_is_short_enough_to_sit_three_to_a_notice() -> None:
    assert len(mint(KEY, option_claims())) < 220


def test_an_option_digest_follows_the_position_and_the_text() -> None:
    assert option_of(0, "Use A") != option_of(1, "Use A")
    assert option_of(1, "Use A") != option_of(1, "Use B")
    assert option_of(1, "Use A") == option_of(1, "Use A")


def test_an_option_token_is_not_the_page_token_of_the_same_question() -> None:
    assert mint(KEY, option_claims()) != mint(KEY, CLAIMS)
    assert verify(KEY, mint(KEY, CLAIMS), NOW).option is None


def test_a_token_cannot_be_edited_into_another_option() -> None:
    version, body, mac = mint(KEY, option_claims(1, "Use B")).split(".")
    other = mint(KEY, option_claims(0, "Use A")).split(".")[1]
    for forged in (
        f"{version}.{other}.{mac}",
        f"v1.{body}.{mac}",
        f"{version}.{body}.{mac[:-2]}AA",
    ):
        with pytest.raises(LinkError):
            verify(KEY, forged, NOW)


def test_an_option_token_expires_like_any_other() -> None:
    with pytest.raises(ExpiredError):
        verify(KEY, mint(KEY, option_claims()), CLAIMS.expires_at)


def test_a_malformed_option_is_not_minted() -> None:
    with pytest.raises(ValueError, match="option"):
        mint(KEY, replace(CLAIMS, option=Option(-1, option_of(0, "x").digest)))
    with pytest.raises(ValueError, match="option"):
        mint(KEY, replace(CLAIMS, option=Option(0, "short")))

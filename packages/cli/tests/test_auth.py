import string
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from idp_fixture import CLIENT_ID, OTHER_KEY, FakeIdp

from relay_auth.verify import CLOCK_SKEW_SECONDS
from relay_cli.auth import (
    AuthConfig,
    AuthError,
    ConfigError,
    LoginRequiredError,
    MemoryStore,
    Pkce,
    Tokens,
    TokenStore,
    access_token,
    authorize_url,
    check_callback,
    check_url,
    revoke,
    s256,
)


def seed(
    idp: FakeIdp, store: TokenStore, *, left: float, refresh: str | None = "refresh-1"
) -> None:
    tokens = Tokens(
        "stored-access", refresh, idp.now().timestamp() + left, "owner@example.com", "sub-1"
    )
    store.set(CLIENT_ID, tokens.dump())


def config(idp: FakeIdp) -> AuthConfig:
    return AuthConfig.create(idp.url, CLIENT_ID, None, idp.issuer)


def test_fresh_token_is_returned_without_a_request(idp: FakeIdp) -> None:
    store = MemoryStore()
    seed(idp, store, left=61)
    assert access_token(config(idp), store, idp.now()) == "stored-access"
    assert idp.token_requests == []


def test_token_near_expiry_is_refreshed_and_the_old_refresh_token_kept(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    store = MemoryStore()
    seed(idp, store, left=60)
    token = access_token(config(idp), store, idp.now())
    assert token != "stored-access"
    assert token in idp.issued
    assert idp.token_requests == [
        {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": "refresh-1"}
    ]
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.access_token == token
    assert stored.refresh_token == "refresh-1"
    assert stored.email == "owner@example.com"
    expected = (idp.now() + timedelta(seconds=idp.expires_in)).timestamp()
    assert expected - 2 <= stored.expires_at <= expected


def test_a_refresh_that_returns_an_id_token_is_read_for_the_email(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.refresh_id_token = True
    store = MemoryStore()
    seed(idp, store, left=60)
    token = access_token(config(idp), store, idp.now())
    assert token in idp.issued
    assert len(idp.issued) == 2
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.email == "owner@example.com"
    assert stored.refresh_token == "refresh-1"


def test_a_new_refresh_token_replaces_the_old_one(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.rotate_refresh = True
    store = MemoryStore()
    seed(idp, store, left=-10)
    access_token(config(idp), store, idp.now())
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.refresh_token not in (None, "refresh-1")
    assert stored.refresh_token in idp.refresh_tokens


def test_a_refresh_long_after_the_tests_were_imported_is_accepted(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    store = MemoryStore()
    seed(idp, store, left=5)
    idp.clock.advance(CLOCK_SKEW_SECONDS * 5)
    token = access_token(config(idp), store, idp.now())
    assert token in idp.issued
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.expires_at == idp.now().timestamp() + idp.expires_in


def test_refused_refresh_raises_and_clears_the_entry(idp: FakeIdp) -> None:
    store = MemoryStore()
    seed(idp, store, left=5, refresh="revoked")
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), store, idp.now())
    assert store.entries == {}


def test_nothing_stored_raises(idp: FakeIdp) -> None:
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), MemoryStore(), idp.now())


def test_expired_entry_without_a_refresh_token_is_cleared(idp: FakeIdp) -> None:
    store = MemoryStore()
    seed(idp, store, left=-5, refresh=None)
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), store, idp.now())
    assert store.entries == {}
    assert idp.token_requests == []


def test_a_provider_outage_keeps_the_entry(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.fail_status = 503
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(AuthError, match="503"):
        access_token(config(idp), store, idp.now())
    assert store.get(CLIENT_ID)


def test_a_damaged_entry_counts_as_logged_out(idp: FakeIdp) -> None:
    store = MemoryStore()
    store.set(CLIENT_ID, "not json")
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), store, idp.now())


def test_a_refreshed_token_with_a_bad_signature_is_refused_and_the_entry_kept(
    idp: FakeIdp,
) -> None:
    idp.grant_refresh("refresh-1")
    idp.signing_key = OTHER_KEY
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(AuthError, match="signature"):
        access_token(config(idp), store, idp.now())
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.access_token == "stored-access"


def test_a_refreshed_token_from_another_issuer_is_refused(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.access_overrides = {"iss": "https://elsewhere.example"}
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(AuthError, match="another issuer"):
        access_token(config(idp), store, idp.now())


@pytest.mark.parametrize(("status", "error"), [(429, "slow_down"), (400, "invalid_request")])
def test_a_throttled_or_malformed_refresh_keeps_the_entry(
    idp: FakeIdp, status: int, error: str
) -> None:
    idp.grant_refresh("refresh-1")
    idp.fail_status = status
    idp.fail_error = error
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(AuthError, match=str(status)):
        access_token(config(idp), store, idp.now())
    assert store.get(CLIENT_ID)


def test_s256_matches_the_rfc_7636_vector() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_pkce_values_are_long_random_and_unreserved_characters() -> None:
    first, second = Pkce.generate(), Pkce.generate()
    assert first.verifier != second.verifier
    assert first.state != second.state
    assert first.nonce != second.nonce
    for pkce in (first, second):
        assert 43 <= len(pkce.verifier) <= 128
        assert len(pkce.verifier) == 86
        assert set(pkce.verifier) <= set(string.ascii_letters + string.digits + "-._~")
        assert pkce.challenge == s256(pkce.verifier)
        assert "=" not in pkce.challenge
        assert len(pkce.state) >= 32
        assert len(pkce.nonce) >= 32


def test_the_authorize_url_asks_for_s256_and_nothing_else(idp: FakeIdp) -> None:
    pkce = Pkce.generate()
    url = authorize_url(config(idp), "http://localhost:1/callback", pkce)
    query = parse_qs(urlsplit(url).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [pkce.challenge]
    assert pkce.verifier not in url
    assert url.startswith(f"{idp.url}/oauth2/authorize?")


def test_a_callback_state_is_compared_for_equality_only() -> None:
    assert check_callback({"state": "abc", "code": "c"}, "abc") == "c"
    for wrong in ("abd", "ab", "abcd", "", "é"):
        with pytest.raises(AuthError, match="state"):
            check_callback({"state": wrong, "code": "c"}, "abc")
    with pytest.raises(AuthError, match="state"):
        check_callback({"code": "c"}, "abc")


def test_provider_error_text_cannot_carry_control_characters() -> None:
    params = {"error": "access_denied", "error_description": "\x1b[2Jgone\r\n" + "x" * 500}
    with pytest.raises(AuthError) as caught:
        check_callback(params, "abc")
    text = str(caught.value)
    assert "\x1b" not in text
    assert "\n" not in text
    assert len(text) < 300


@pytest.mark.parametrize("error", [["invalid_grant"], {"a": 1}, 7, None, True])
def test_a_refresh_error_that_is_not_a_string_keeps_the_entry(idp: FakeIdp, error: object) -> None:
    idp.grant_refresh("refresh-1")
    idp.fail_status = 400
    idp.fail_error = error
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(AuthError, match="400"):
        access_token(config(idp), store, idp.now())
    assert store.get(CLIENT_ID)


@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client"])
def test_a_rejected_client_keeps_the_entry_and_says_so(idp: FakeIdp, error: str) -> None:
    idp.grant_refresh("refresh-1")
    idp.fail_status = 400
    idp.fail_error = error
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(AuthError, match=f"rejected the client \\({error}\\)"):
        access_token(config(idp), store, idp.now())
    assert store.get(CLIENT_ID)


def test_only_invalid_grant_clears_the_entry(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.fail_status = 400
    idp.fail_error = "invalid_grant"
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), store, idp.now())
    assert store.entries == {}


def test_a_token_answer_is_read_only_up_to_the_cap(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.flood_token = 50_000_000
    store = MemoryStore()
    seed(idp, store, left=5)
    with pytest.raises(AuthError, match="larger than"):
        access_token(config(idp), store, idp.now())
    assert store.get(CLIENT_ID)


@pytest.mark.parametrize(
    "url",
    [
        "https://user@auth.example.com",
        "https://user:pw@auth.example.com",
        "https://auth.example.com?x=1",
        "https://auth.example.com/#frag",
        "https://auth.example.com/path?",
        "http://user@localhost:9000",
        "http://localhost:9000?x=1",
        "http://localhost:9000/#frag",
        "http://localhost.evil.example",
        "http://127.0.0.1.evil.example",
        "http://127.0.0.1@evil.example",
        "http://evil.example#@127.0.0.1",
        "http://2130706433",
        "http://0x7f000001",
        "http://0x7f.0.0.1",
        "http://0177.0.0.1",
        "http://127.1",
        "http://localhost.",
        "http://192.168.0.1",
        "http://0.0.0.0",
        "https://",
        "https:///path",
        "//auth.example.com",
        "auth.example.com",
        "",
    ],
)
def test_check_url_refuses(url: str) -> None:
    with pytest.raises(ConfigError):
        check_url(url)


@pytest.mark.parametrize(
    "body",
    [
        b"[" * 60000,
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": 1, "a": 2}',
        b"\xff\xfe{}",
        b"not json",
    ],
)
def test_an_unreadable_provider_answer_is_an_auth_error(idp: FakeIdp, body: bytes) -> None:
    idp.revoke_raw = body
    with pytest.raises(AuthError, match="unreadable answer"):
        revoke(idp.url, CLIENT_ID, "refresh-1")

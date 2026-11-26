from datetime import UTC, datetime, timedelta

import pytest
from idp_fixture import CLIENT_ID, OTHER_KEY, FakeIdp

from relay_cli.auth import (
    AuthConfig,
    AuthError,
    LoginRequiredError,
    MemoryStore,
    Tokens,
    TokenStore,
    access_token,
)

NOW = datetime.now(UTC)


def seed(store: TokenStore, *, left: float, refresh: str | None = "refresh-1") -> None:
    tokens = Tokens("stored-access", refresh, NOW.timestamp() + left, "owner@example.com", "sub-1")
    store.set(CLIENT_ID, tokens.dump())


def config(idp: FakeIdp) -> AuthConfig:
    return AuthConfig.create(idp.url, CLIENT_ID, None, idp.issuer)


def test_fresh_token_is_returned_without_a_request(idp: FakeIdp) -> None:
    store = MemoryStore()
    seed(store, left=61)
    assert access_token(config(idp), store, NOW) == "stored-access"
    assert idp.token_requests == []


def test_token_near_expiry_is_refreshed_and_the_old_refresh_token_kept(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    store = MemoryStore()
    seed(store, left=60)
    token = access_token(config(idp), store, NOW)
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
    assert stored.expires_at == (NOW + timedelta(seconds=idp.expires_in)).timestamp()


def test_a_new_refresh_token_replaces_the_old_one(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.rotate_refresh = True
    store = MemoryStore()
    seed(store, left=-10)
    access_token(config(idp), store, NOW)
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.refresh_token not in (None, "refresh-1")
    assert stored.refresh_token in idp.refresh_tokens


def test_refused_refresh_raises_and_clears_the_entry(idp: FakeIdp) -> None:
    store = MemoryStore()
    seed(store, left=5, refresh="revoked")
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), store, NOW)
    assert store.entries == {}


def test_nothing_stored_raises(idp: FakeIdp) -> None:
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), MemoryStore(), NOW)


def test_expired_entry_without_a_refresh_token_is_cleared(idp: FakeIdp) -> None:
    store = MemoryStore()
    seed(store, left=-5, refresh=None)
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), store, NOW)
    assert store.entries == {}
    assert idp.token_requests == []


def test_a_provider_outage_keeps_the_entry(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.fail_status = 503
    store = MemoryStore()
    seed(store, left=5)
    with pytest.raises(AuthError, match="503"):
        access_token(config(idp), store, NOW)
    assert store.get(CLIENT_ID)


def test_a_damaged_entry_counts_as_logged_out(idp: FakeIdp) -> None:
    store = MemoryStore()
    store.set(CLIENT_ID, "not json")
    with pytest.raises(LoginRequiredError):
        access_token(config(idp), store, NOW)


def test_a_refreshed_token_with_a_bad_signature_is_refused_and_the_entry_kept(
    idp: FakeIdp,
) -> None:
    idp.grant_refresh("refresh-1")
    idp.signing_key = OTHER_KEY
    store = MemoryStore()
    seed(store, left=5)
    with pytest.raises(AuthError, match="signature"):
        access_token(config(idp), store, NOW)
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.access_token == "stored-access"


def test_a_refreshed_token_from_another_issuer_is_refused(idp: FakeIdp) -> None:
    idp.grant_refresh("refresh-1")
    idp.access_overrides = {"iss": "https://elsewhere.example"}
    store = MemoryStore()
    seed(store, left=5)
    with pytest.raises(AuthError, match="another issuer"):
        access_token(config(idp), store, NOW)


@pytest.mark.parametrize(("status", "error"), [(429, "slow_down"), (400, "invalid_request")])
def test_a_throttled_or_malformed_refresh_keeps_the_entry(
    idp: FakeIdp, status: int, error: str
) -> None:
    idp.grant_refresh("refresh-1")
    idp.fail_status = status
    idp.fail_error = error
    store = MemoryStore()
    seed(store, left=5)
    with pytest.raises(AuthError, match=str(status)):
        access_token(config(idp), store, NOW)
    assert store.get(CLIENT_ID)

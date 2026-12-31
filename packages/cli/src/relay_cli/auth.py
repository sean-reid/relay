"""Owner login: OAuth authorization code flow with PKCE, token storage, refresh."""

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import urllib.parse
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from relay_auth import strictjson
from relay_auth.netio import TooLargeError, request
from relay_auth.verify import TokenError, Verifier
from relay_domain.commandline import relay_command

DEFAULT_SCOPES = "openid email relay-api/runs:read relay-api/runs:write"
REFRESH_MARGIN_SECONDS = 60
MAX_LIFETIME_SECONDS = 10 * 365 * 24 * 3600
NOT_LOGGED_IN = "not logged in"
LOGIN_EXPIRED = "the login has expired"
LOGIN_UNREADABLE = "the stored login cannot be read"
SIGNED_IN, ACCESS_EXPIRED, STOPS = "signed_in", "access_token_expired", "would_stop"
CLIENT_ERRORS = ("invalid_client", "unauthorized_client")


class ConfigError(ValueError):
    """A required setting is missing or unusable."""


class AuthError(Exception):
    """The provider or the callback refused the login."""


class LoginRequiredError(Exception):
    """No usable stored login; run relay login."""


@runtime_checkable
class TokenStore(Protocol):
    def get(self, account: str) -> str | None: ...
    def set(self, account: str, value: str) -> None: ...
    def delete(self, account: str) -> None: ...
    def exclusive(self) -> AbstractContextManager[None]: ...


class MemoryStore:
    """Keeps entries in a dict."""

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}

    def get(self, account: str) -> str | None:
        return self.entries.get(account)

    def set(self, account: str, value: str) -> None:
        self.entries[account] = value

    def delete(self, account: str) -> None:
        self.entries.pop(account, None)

    def exclusive(self) -> AbstractContextManager[None]:
        return nullcontext()


@dataclass(frozen=True)
class AuthConfig:
    url: str
    client_id: str
    scopes: str
    issuer: str

    @classmethod
    def create(
        cls, url: str | None, client_id: str | None, scopes: str | None, issuer: str | None
    ) -> "AuthConfig":
        if not url:
            raise ConfigError("RELAY_AUTH_URL is not set; pass --auth-url or export it")
        if not issuer:
            raise ConfigError("RELAY_AUTH_ISSUER is not set; pass --issuer or export it")
        return cls(
            check_url(url),
            require_client_id(client_id),
            (scopes or DEFAULT_SCOPES).strip(),
            check_url(issuer, "RELAY_AUTH_ISSUER"),
        )

    def verifier(self) -> Verifier:
        return Verifier(self.issuer, (self.client_id,))


def missing_settings(url: str | None, client_id: str | None, issuer: str | None) -> list[str]:
    """The variables a login needs that are not set, in the order `AuthConfig.create` checks."""
    return [
        name
        for name, value in (
            ("RELAY_AUTH_URL", url),
            ("RELAY_AUTH_ISSUER", issuer),
            ("RELAY_CLI_CLIENT_ID", client_id),
        )
        if not value
    ]


def unusable_settings(url: str | None, issuer: str | None) -> list[str]:
    """What `check_url` says of each of the two URLs that is set and cannot be used."""
    found = []
    for value, name in ((url, "RELAY_AUTH_URL"), (issuer, "RELAY_AUTH_ISSUER")):
        if value:
            try:
                check_url(value, name)
            except ConfigError as error:
                found.append(str(error))
    return found


def require_client_id(client_id: str | None) -> str:
    if not client_id:
        raise ConfigError("RELAY_CLI_CLIENT_ID is not set; pass --client-id or export it")
    return client_id


def check_url(url: str, name: str = "RELAY_AUTH_URL") -> str:
    """Return url without a trailing slash; plain http is allowed only for loopback hosts."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    plain = parts.scheme == "http" and _is_loopback(host)
    clean = host and "@" not in parts.netloc and "?" not in url and "#" not in url
    if (parts.scheme == "https" or plain) and clean:
        return url.rstrip("/")
    raise ConfigError(f"{name} must be an https URL, or http on a loopback host")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Pkce:
    verifier: str
    challenge: str
    state: str
    nonce: str

    @classmethod
    def generate(cls) -> "Pkce":
        verifier = secrets.token_urlsafe(64)
        return cls(verifier, s256(verifier), secrets.token_urlsafe(32), secrets.token_urlsafe(32))


def s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def authorize_url(config: AuthConfig, redirect_uri: str, pkce: Pkce) -> str:
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": config.client_id,
            "redirect_uri": redirect_uri,
            "scope": config.scopes,
            "state": pkce.state,
            "nonce": pkce.nonce,
            "code_challenge": pkce.challenge,
            "code_challenge_method": "S256",
        },
        quote_via=urllib.parse.quote,
    )
    return f"{config.url}/oauth2/authorize?{query}"


def plain(text: str) -> str:
    """Printable ASCII only and at most 200 characters, so a callback cannot drive the terminal."""
    return "".join(c if " " <= c <= "~" else "?" for c in text[:200])


def check_callback(params: dict[str, str], state: str) -> str:
    """Return the authorization code from callback parameters, or raise AuthError."""
    if "error" in params:
        detail = params.get("error_description")
        raise AuthError(
            f"login refused: {plain(params['error'])}" + (f": {plain(detail)}" if detail else "")
        )
    if not hmac.compare_digest(params.get("state", "").encode(), state.encode()):
        raise AuthError("callback state did not match; the login was not started here")
    if not params.get("code"):
        raise AuthError("callback carried no authorization code")
    return params["code"]


@dataclass(frozen=True)
class Tokens:
    access_token: str
    refresh_token: str | None
    expires_at: float
    email: str | None
    sub: str | None

    def dump(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def load(cls, raw: str | None) -> "Tokens | None":
        try:
            data = json.loads(raw) if raw else None
            return cls(**data) if isinstance(data, dict) else None
        except (ValueError, TypeError):
            return None


def _post(url: str, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """POST a form and return the status and JSON object; unreadable JSON is an AuthError."""
    try:
        status, body = request("POST", url, form)
    except TooLargeError as error:
        raise AuthError(str(error)) from None
    if not body:
        return status, {}
    try:
        data = strictjson.loads(body)
    except (ValueError, RecursionError):
        raise AuthError(f"the sign-in service sent an unreadable answer (HTTP {status})") from None
    return status, data if isinstance(data, dict) else {}


def _refused(status: int, body: dict[str, Any], what: str) -> AuthError:
    reason = body.get("error")
    detail = f": {plain(reason)}" if isinstance(reason, str) else ""
    return AuthError(f"{what} failed with HTTP {status}{detail}")


def exchange_code(
    config: AuthConfig, code: str, redirect_uri: str, pkce: Pkce, now: datetime
) -> Tokens:
    status, body = _post(
        f"{config.url}/oauth2/token",
        {
            "grant_type": "authorization_code",
            "client_id": config.client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": pkce.verifier,
        },
    )
    access = body.get("access_token")
    if status != 200 or not isinstance(access, str) or not access:
        raise _refused(status, body, "the token request")
    try:
        return _verified(config, body, access, now, pkce.nonce)
    except TokenError as error:
        raise AuthError(str(error)) from None


def _verified(
    config: AuthConfig, body: dict[str, Any], access: str, now: datetime, nonce: str
) -> Tokens:
    verifier = config.verifier()
    claims = verifier.access(access, now.timestamp())
    email, sub = None, claims.get("sub")
    id_token = body.get("id_token")
    if isinstance(id_token, str) and id_token:
        identity = verifier.identity(id_token, now.timestamp(), nonce)
        email, sub = identity.get("email"), identity.get("sub")
    elif "openid" in config.scopes.split():
        raise TokenError("the token answer carried no ID token")
    expires = _expiry(body, now, claims["exp"])
    return _tokens(access, expires, email, sub, body.get("refresh_token"))


def _expiry(body: dict[str, Any], now: datetime, token_exp: float) -> float:
    """The sooner of the token's own exp and now plus the answer's expires_in."""
    if "expires_in" not in body:
        return float(token_exp)
    lifetime = body["expires_in"]
    if (
        isinstance(lifetime, bool)
        or not isinstance(lifetime, int | float)
        or not 0 < lifetime <= MAX_LIFETIME_SECONDS
    ):
        raise TokenError("the token answer carried an unusable expires_in")
    return min(now.timestamp() + float(lifetime), float(token_exp))


def _tokens(access: str, expires: float, email: Any, sub: Any, refresh: Any) -> Tokens:
    return Tokens(
        access,
        refresh if isinstance(refresh, str) and refresh else None,
        expires,
        email if isinstance(email, str) else None,
        sub if isinstance(sub, str) else None,
    )


def access_token(config: AuthConfig, store: TokenStore, now: datetime) -> str:
    """Return a valid access token, refreshing it when under a minute remains."""
    with store.exclusive():
        return _current_token(config, store, now)


def login_state(config: AuthConfig, store: TokenStore, now: datetime) -> tuple[str, str | None]:
    """What `access_token` would find in the store, without refreshing or changing it.

    Returns SIGNED_IN, ACCESS_EXPIRED (a refresh token exists; only a request can say whether
    the provider still honours it), or STOPS with the reason `access_token` would stop for.
    """
    stored = Tokens.load(store.get(config.client_id))
    if stored is None:
        return STOPS, NOT_LOGGED_IN
    expires = stored.expires_at
    if isinstance(expires, bool) or not isinstance(expires, int | float):
        return STOPS, LOGIN_UNREADABLE
    try:
        remaining = expires - now.timestamp()
    except OverflowError:
        return STOPS, LOGIN_UNREADABLE
    if remaining > REFRESH_MARGIN_SECONDS:
        return SIGNED_IN, None
    if stored.refresh_token:
        return ACCESS_EXPIRED, None
    return STOPS, LOGIN_EXPIRED


def _current_token(config: AuthConfig, store: TokenStore, now: datetime) -> str:
    stored = Tokens.load(store.get(config.client_id))
    if stored is None:
        raise LoginRequiredError(f"{NOT_LOGGED_IN}; run {relay_command('login')}")
    if stored.expires_at - now.timestamp() > REFRESH_MARGIN_SECONDS:
        return stored.access_token
    if stored.refresh_token is None:
        store.delete(config.client_id)
        raise LoginRequiredError(f"{LOGIN_EXPIRED}; run {relay_command('login')}")
    status, body = _post(
        f"{config.url}/oauth2/token",
        {
            "grant_type": "refresh_token",
            "client_id": config.client_id,
            "refresh_token": stored.refresh_token,
        },
    )
    access = body.get("access_token")
    if status != 200 or not isinstance(access, str) or not access:
        error = body.get("error")
        if error == "invalid_grant":
            store.delete(config.client_id)
            raise LoginRequiredError(f"the login was refused; run {relay_command('login')}")
        if error in CLIENT_ERRORS:
            raise AuthError(
                f"the provider rejected the client ({error}); check RELAY_CLI_CLIENT_ID "
                "and the pool's client settings. The stored login was kept"
            )
        raise _refused(status, body, "the token refresh")
    try:
        verifier = config.verifier()
        claims = verifier.access(access, now.timestamp())
        expires = _expiry(body, now, claims["exp"])
        email = stored.email
        id_token = body.get("id_token")
        if isinstance(id_token, str) and id_token:
            email = verifier.identity(id_token, now.timestamp(), None).get("email", email)
    except TokenError as error:
        raise AuthError(str(error)) from None
    refresh = body.get("refresh_token") or stored.refresh_token
    renewed = _tokens(access, expires, email, stored.sub, refresh)
    store.set(config.client_id, renewed.dump())
    return renewed.access_token


def revoke(url: str, client_id: str, refresh_token: str) -> None:
    """Ask the provider to revoke a refresh token; raises AuthError if it refuses."""
    status, body = _post(f"{url}/oauth2/revoke", {"token": refresh_token, "client_id": client_id})
    if status != 200:
        raise _refused(status, body, "revoking the token")

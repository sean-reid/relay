"""Owner login for agentctl: OAuth authorization code flow with PKCE, token storage, refresh."""

import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

import keyring
import keyring.errors

SERVICE = "relay-agentctl"
DEFAULT_SCOPES = "openid email"
REFRESH_MARGIN_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 10


class ConfigError(ValueError):
    """A required setting is missing or unusable."""


class AuthError(Exception):
    """The provider or the callback refused the login."""


class LoginRequiredError(Exception):
    """No usable stored login; run agentctl login."""


@runtime_checkable
class TokenStore(Protocol):
    def get(self, account: str) -> str | None: ...
    def set(self, account: str, value: str) -> None: ...
    def delete(self, account: str) -> None: ...


class KeyringStore:
    """Stores entries in the platform keyring (the Keychain on macOS)."""

    def get(self, account: str) -> str | None:
        return keyring.get_password(SERVICE, account)

    def set(self, account: str, value: str) -> None:
        keyring.set_password(SERVICE, account, value)

    def delete(self, account: str) -> None:
        with contextlib.suppress(keyring.errors.PasswordDeleteError):
            keyring.delete_password(SERVICE, account)


class MemoryStore:
    """Keeps entries in a dict, for tests and machines without a keychain."""

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}

    def get(self, account: str) -> str | None:
        return self.entries.get(account)

    def set(self, account: str, value: str) -> None:
        self.entries[account] = value

    def delete(self, account: str) -> None:
        self.entries.pop(account, None)


@dataclass(frozen=True)
class AuthConfig:
    url: str
    client_id: str
    scopes: str

    @classmethod
    def create(cls, url: str | None, client_id: str | None, scopes: str | None) -> "AuthConfig":
        if not url:
            raise ConfigError("RELAY_AUTH_URL is not set; pass --auth-url or export it")
        return cls(check_url(url), require_client_id(client_id), (scopes or DEFAULT_SCOPES).strip())


def require_client_id(client_id: str | None) -> str:
    if not client_id:
        raise ConfigError("RELAY_CLI_CLIENT_ID is not set; pass --client-id or export it")
    return client_id


def check_url(url: str) -> str:
    """Return url without a trailing slash; plain http is allowed only for loopback hosts."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme == "https" and host:
        return url.rstrip("/")
    if parts.scheme == "http" and _is_loopback(host):
        return url.rstrip("/")
    raise ConfigError(f"RELAY_AUTH_URL must be an https URL, or http on a loopback host: {url}")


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


def check_callback(params: dict[str, str], state: str) -> str:
    """Return the authorization code from callback parameters, or raise AuthError."""
    if "error" in params:
        detail = params.get("error_description")
        raise AuthError(f"login refused: {params['error']}" + (f": {detail}" if detail else ""))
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
    request = urllib.request.Request(
        url,
        urllib.parse.urlencode(form).encode(),
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status, body = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, body = error.code, error.read()
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    return status, data if isinstance(data, dict) else {}


def claims(token: str) -> dict[str, Any]:
    # The token came straight from the token endpoint over TLS, so the signature is not checked.
    try:
        payload = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise AuthError("the ID token is not a JWT") from None
    if not isinstance(data, dict):
        raise AuthError("the ID token is not a JWT")
    return data


def _refused(status: int, body: dict[str, Any], what: str) -> AuthError:
    reason = body.get("error")
    detail = f": {reason}" if isinstance(reason, str) else ""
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
    email = sub = None
    id_token = body.get("id_token")
    if isinstance(id_token, str) and id_token:
        identity = claims(id_token)
        if not hmac.compare_digest(str(identity.get("nonce", "")).encode(), pkce.nonce.encode()):
            raise AuthError("the ID token's nonce did not match the one sent")
        email, sub = identity.get("email"), identity.get("sub")
    return _tokens(body, access, now, email, sub, body.get("refresh_token"))


def _tokens(
    body: dict[str, Any], access: str, now: datetime, email: Any, sub: Any, refresh: Any
) -> Tokens:
    lifetime = body.get("expires_in")
    seconds = float(lifetime) if isinstance(lifetime, int | float) else 3600.0
    return Tokens(
        access,
        refresh if isinstance(refresh, str) and refresh else None,
        now.timestamp() + seconds,
        email if isinstance(email, str) else None,
        sub if isinstance(sub, str) else None,
    )


def access_token(config: AuthConfig, store: TokenStore, now: datetime) -> str:
    """Return a valid access token, refreshing it when under a minute remains."""
    stored = Tokens.load(store.get(config.client_id))
    if stored is None:
        raise LoginRequiredError("not logged in; run agentctl login")
    if stored.expires_at - now.timestamp() > REFRESH_MARGIN_SECONDS:
        return stored.access_token
    if stored.refresh_token is None:
        store.delete(config.client_id)
        raise LoginRequiredError("the login has expired; run agentctl login")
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
        if 400 <= status < 500:
            store.delete(config.client_id)
            raise LoginRequiredError("the login was refused; run agentctl login")
        raise _refused(status, body, "the token refresh")
    refresh = body.get("refresh_token") or stored.refresh_token
    renewed = _tokens(body, access, now, stored.email, stored.sub, refresh)
    store.set(config.client_id, renewed.dump())
    return renewed.access_token


def revoke(url: str, client_id: str, refresh_token: str) -> None:
    """Ask the provider to revoke a refresh token; raises AuthError if it refuses."""
    status, body = _post(f"{url}/oauth2/revoke", {"token": refresh_token, "client_id": client_id})
    if status != 200:
        raise _refused(status, body, "revoking the token")

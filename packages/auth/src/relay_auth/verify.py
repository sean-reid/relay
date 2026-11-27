"""Check the signature and claims of the tokens an issuer hands out."""

import base64
import binascii
import hmac
import re
import threading
import time
from collections.abc import Collection
from typing import Any, TypeGuard

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from relay_auth import strictjson
from relay_auth.netio import MAX_BODY_BYTES, TooLargeError, request

ALGORITHM = "RS256"
CLOCK_SKEW_SECONDS = 60
JWKS_TTL_SECONDS = 3600
JWKS_RETRY_SECONDS = 30
MIN_KEY_BITS = 2048
MAX_TIMESTAMP = 253402300799
SEGMENT = re.compile(r"[A-Za-z0-9_-]+")


class TokenError(Exception):
    """A token failed verification."""


def _b64(part: str) -> bytes:
    if not SEGMENT.fullmatch(part):
        raise TokenError("the token is not a JWT")
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (ValueError, binascii.Error):
        raise TokenError("the token is not a JWT") from None


def _json(part: str) -> dict[str, Any]:
    try:
        data = strictjson.loads(_b64(part))
    except (ValueError, RecursionError):
        raise TokenError("the token is not a JWT") from None
    if not isinstance(data, dict):
        raise TokenError("the token is not a JWT")
    return data


def _number(value: Any) -> TypeGuard[int | float]:
    """A timestamp: a non-bool number from 0 to the year 9999, never converted or rounded."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return 0 <= value <= MAX_TIMESTAMP


class Verifier:
    """Verifies RS256 tokens from one issuer for a set of clients, caching the issuer's JWKS."""

    def __init__(self, issuer: str, client_ids: Collection[str]) -> None:
        self._issuer = issuer
        self._client_ids = frozenset(client_ids)
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched: float | None = None
        self._attempted: float | None = None
        self._lock = threading.Lock()

    def access(self, token: str, now: float) -> dict[str, Any]:
        claims = self._verify(token, now, "access")
        owner = claims.get("client_id", claims.get("aud"))
        if not isinstance(owner, str) or owner not in self._client_ids:
            raise TokenError("the access token was issued to another client")
        return claims

    def identity(self, token: str, now: float, nonce: str | None) -> dict[str, Any]:
        claims = self._verify(token, now, "id")
        audience = claims.get("aud")
        azp = claims.get("azp")
        if not (
            (isinstance(audience, str) and audience in self._client_ids)
            or (
                isinstance(audience, list)
                and isinstance(azp, str)
                and azp in self._client_ids
                and azp in audience
            )
        ):
            raise TokenError("the ID token was issued to another client")
        if nonce is not None:
            sent = claims.get("nonce")
            if not isinstance(sent, str) or not hmac.compare_digest(sent.encode(), nonce.encode()):
                raise TokenError("the ID token's nonce did not match the one sent")
        return claims

    def _verify(self, token: str, now: float, use: str) -> dict[str, Any]:
        parts = token.split(".")
        if len(parts) != 3:
            raise TokenError("the token is not a JWT")
        header, claims, signature = _json(parts[0]), _json(parts[1]), _b64(parts[2])
        if "crit" in header:
            raise TokenError("the token carries critical header extensions")
        if header.get("alg") != ALGORITHM:
            raise TokenError(f"the token is not signed with {ALGORITHM}")
        kid = header.get("kid")
        if not isinstance(kid, str):
            raise TokenError("the token names no signing key")
        key = self._key(kid)
        try:
            key.verify(
                signature,
                f"{parts[0]}.{parts[1]}".encode("ascii"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except (InvalidSignature, UnicodeEncodeError):
            raise TokenError("the token's signature is not valid") from None
        self._check_claims(claims, now, use)
        return claims

    def _check_claims(self, claims: dict[str, Any], now: float, use: str) -> None:
        if claims.get("iss") != self._issuer:
            raise TokenError("the token came from another issuer")
        if claims.get("token_use") != use:
            raise TokenError(f"the token is not an {use} token")
        expires = claims.get("exp")
        if not _number(expires):
            raise TokenError("the token has no expiry")
        if expires + CLOCK_SKEW_SECONDS <= now:
            raise TokenError("the token has expired")
        starts = claims.get("nbf")
        if starts is not None and (not _number(starts) or starts - CLOCK_SKEW_SECONDS > now):
            raise TokenError("the token is not valid yet; check this machine's clock")
        issued = claims.get("iat")
        if issued is not None and (not _number(issued) or issued - CLOCK_SKEW_SECONDS > now):
            raise TokenError("the token was issued in the future; check this machine's clock")
        if not isinstance(claims.get("sub"), str):
            raise TokenError("the token names no subject")

    def _due(self, kid: str) -> bool:
        age = None if self._fetched is None else time.monotonic() - self._fetched
        return (
            age is None
            or age > JWKS_TTL_SECONDS
            or (kid not in self._keys and age > JWKS_RETRY_SECONDS)
        )

    def _key(self, kid: str) -> rsa.RSAPublicKey:
        if self._due(kid):
            with self._lock:
                if self._due(kid):
                    recent = (
                        self._attempted is not None
                        and time.monotonic() - self._attempted < JWKS_RETRY_SECONDS
                    )
                    if not recent:
                        self._fetch()
                    elif kid not in self._keys:
                        raise TokenError(
                            "the issuer's signing keys could not be fetched; try again"
                        )
        key = self._keys.get(kid)
        if key is None:
            raise TokenError("the token was signed with a key the issuer does not publish")
        return key

    def _fetch(self) -> None:
        url = f"{self._issuer}/.well-known/jwks.json"
        self._attempted = time.monotonic()
        try:
            status, body = request("GET", url, limit=MAX_BODY_BYTES)
        except (ConnectionError, TooLargeError) as error:
            raise TokenError(f"could not fetch the issuer's signing keys: {error}") from None
        if status != 200:
            raise TokenError(f"the issuer's signing keys were refused (HTTP {status})")
        try:
            listed = strictjson.loads(body).get("keys")
        except (ValueError, AttributeError, RecursionError):
            raise TokenError("the issuer's signing keys are not JSON") from None
        keys: dict[str, rsa.RSAPublicKey] = {}
        for entry in listed if isinstance(listed, list) else []:
            key = _public_key(entry)
            if key is not None:
                keys[entry["kid"]] = key
        self._keys = keys
        self._fetched = time.monotonic()


def _public_key(entry: Any) -> rsa.RSAPublicKey | None:
    if not isinstance(entry, dict) or entry.get("kty") != "RSA":
        return None
    if entry.get("use", "sig") != "sig" or entry.get("alg", ALGORITHM) != ALGORITHM:
        return None
    if not isinstance(entry.get("kid"), str):
        return None
    try:
        numbers = rsa.RSAPublicNumbers(
            int.from_bytes(_b64(entry["e"]), "big"), int.from_bytes(_b64(entry["n"]), "big")
        )
        key = numbers.public_key()
    except (KeyError, TypeError, ValueError, TokenError):
        return None
    return key if key.key_size >= MIN_KEY_BITS else None

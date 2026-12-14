"""The signed token a notice carries so one question can be answered without logging in."""

import base64
import binascii
import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from relay_domain.questions import QUESTION_ID_PATTERN

LIFETIME = timedelta(hours=24)
MIN_KEY_BYTES = 32
PATH = "/a/"
_VERSION = "v1"
_PARTS = 3
_MAC_BYTES = 32


class LinkError(Exception):
    """The token is not one this key signed."""


class ExpiredError(LinkError):
    """The token is genuine and past its expiry."""


@dataclass(frozen=True)
class Claims:
    """What a token binds: the run, the question, the version it had when the notice went out,
    and the instant the token stops working."""

    run_id: str
    question_id: str
    version: int
    expires_at: datetime


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(text: str) -> bytes:
    if not text.isascii():
        raise LinkError("the token is malformed")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise LinkError("the token is malformed") from None


def _mac(key: bytes, body: str) -> bytes:
    return hmac.new(key, f"{_VERSION}.{body}".encode("ascii"), hashlib.sha256).digest()


def _checked(key: bytes) -> bytes:
    if len(key) < MIN_KEY_BYTES:
        raise ValueError(f"the signing key is at least {MIN_KEY_BYTES} bytes")
    return key


def mint(key: bytes, claims: Claims) -> str:
    """The token for `claims`, signed with `key`."""
    if claims.expires_at.tzinfo is None or "/" in claims.run_id or claims.version < 0:
        raise ValueError("claims are an aware time, a run id and a non-negative version")
    fields = [
        claims.run_id,
        claims.question_id,
        str(claims.version),
        str(int(claims.expires_at.timestamp())),
    ]
    body = _encode("/".join(fields).encode("ascii"))
    return f"{_VERSION}.{body}.{_encode(_mac(_checked(key), body))}"


def verify(key: bytes, token: str, now: datetime) -> Claims:
    """The claims of `token`. Raises `LinkError` when it is malformed or was not signed with
    `key`, and `ExpiredError` when it is genuine and past its expiry."""
    parts = token.split(".")
    if len(parts) != _PARTS or parts[0] != _VERSION or len(token) > 1024:
        raise LinkError("the token is malformed")
    _, body, mac = parts
    if _encode(_decode(body)) != body:
        raise LinkError("the token is malformed")
    if _encode(_decode(mac)) != mac:
        raise LinkError("the token is malformed")
    given = _decode(mac)
    if len(given) != _MAC_BYTES or not hmac.compare_digest(given, _mac(_checked(key), body)):
        raise LinkError("the token was not signed here")
    try:
        run_id, question_id, version, expires = _decode(body).decode("ascii").split("/")
        claims = Claims(
            run_id, question_id, int(version), datetime.fromtimestamp(int(expires), UTC)
        )
    except (ValueError, OverflowError, OSError):
        raise LinkError("the token is malformed") from None
    if not question_id or claims.version < 0 or not _is_question_id(question_id):
        raise LinkError("the token is malformed")
    if now >= claims.expires_at:
        raise ExpiredError("the token has expired")
    return claims


def _is_question_id(text: str) -> bool:
    return re.fullmatch(QUESTION_ID_PATTERN, text) is not None


def link_path(key: bytes, claims: Claims) -> str:
    """The dashboard path that opens the answer page for `claims`."""
    return f"{PATH}{mint(key, claims)}"

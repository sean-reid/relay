"""What counts as a credential in text."""

import re

USERINFO = re.compile(r"(?<=://)[^/\s@]+@")
KEYS = (
    r"\b(?:gh[pousr]_|github_pat_)\w+|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\bAKIA[0-9A-Z]{16}\b"
    r"|\bsk-[\w-]{20,}|\btk_[A-Za-z0-9]{29}\b"
)
BEARER = r"(?i:bearer\s+)"
TOKEN = re.compile(KEYS + "|" + BEARER + r"[\w.~+/=-]+")
OWNER_TOKEN = re.compile(
    KEYS + "|" + BEARER + r"(?:(?=[\w~+/=-]*(?:\d|\.\w))[\w.~+/=-]+|[\w~+/=-]{16,})"
)
QUERY = re.compile(r"(?i)([?&](?:access_token|token|key|secret|password|sig|signature)=)[^&\s]*")


def credential_start(text: str) -> str | None:
    """The first four characters of the first part of owner-written `text` that looks like a
    credential, or None."""
    matches = [
        match for pattern in (USERINFO, OWNER_TOKEN, QUERY) if (match := pattern.search(text))
    ]
    return min(matches, key=lambda match: match.start()).group(0)[:4] if matches else None

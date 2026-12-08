"""Turn an error message into one sentence that is safe to store and show.

No local path, URL credential, or token survives. A removed location is replaced by a noun, so
the sentence still reads as one.
"""

import re

MAX_SENTENCE = 300
PATH_NOUN = "a local path"
_NOUNS = (PATH_NOUN, "the remote", "the key file", "the work directory", "the home directory")
_COMMIT = re.compile(r"\b([0-9a-f]{8})[0-9a-f]{32}\b")
_USERINFO = re.compile(r"(?<=://)[^/\s@]+@")
_KEYS = (
    r"\b(?:gh[pousr]_|github_pat_)\w+|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\bAKIA[0-9A-Z]{16}\b"
    r"|\bsk-[\w-]{20,}"
)
_BEARER = r"(?i:bearer\s+)"
_TOKEN = re.compile(_KEYS + "|" + _BEARER + r"[\w.~+/=-]+")
_OWNER_TOKEN = re.compile(
    _KEYS + "|" + _BEARER + r"(?:(?=[\w~+/=-]*(?:\d|\.\w))[\w.~+/=-]+|[\w~+/=-]{16,})"
)
_QUERY = re.compile(r"(?i)([?&](?:access_token|token|key|secret|password|sig|signature)=)[^&\s]*")
_FILE_URL = re.compile(r"file://\S*")
_QUOTED = re.compile(r"""(['"])(?:~[\w.-]*)?/[^'"]*\1""")
_PATH = re.compile(
    r"(?<![\w/])\.{1,2}(?:/[\w.@+~%-]+)+/?|(?<![\w/.])(?!//)(?:~[\w.-]*)?(?:/[\w.@+~%-]+)+/?|(?<![\w/.])~[\w.-]*/"
)
_TWICE = re.compile(r"\b(" + "|".join(_NOUNS) + r")(?:\s*(?:and\s+|,\s*)?\1)+")


KEPT_NAMES = (
    "/relay/secrets/github-app-id",
    "/relay/secrets/github-app-key",
    "/relay/config/broker_repositories",
)
_KEPT = re.compile("|".join(re.escape(name) for name in KEPT_NAMES))
_HELD = re.compile("\x00([0-9]+)\x00")


def without_credentials(text: str, owner: bool = False) -> str:
    """`text` with each URL credential, token and secret query value removed or marked.

    Text the owner wrote keeps "bearer" as a word unless a token-like string follows it: a digit,
    a dot inside the word, or sixteen characters or more.
    """
    token = _OWNER_TOKEN if owner else _TOKEN
    return _QUERY.sub(r"\1[redacted]", token.sub("[redacted]", _USERINFO.sub("", text)))


def credential_start(text: str) -> str | None:
    """The first four characters of the first part of owner-written `text` that looks like a
    credential, or None."""
    matches = [
        match for pattern in (_USERINFO, _OWNER_TOKEN, _QUERY) if (match := pattern.search(text))
    ]
    return min(matches, key=lambda match: match.start()).group(0)[:4] if matches else None


def sentence(error: Exception, hidden: tuple[tuple[str, str], ...] = ()) -> str:
    """One line a person can read.

    Each `hidden` pair is a string to remove and the noun that stands in for it.
    """
    text = " ".join(str(error).split())
    text = text.replace("\x00", "")
    names = _KEPT.findall(text)
    parts = iter(range(len(names)))
    text = _KEPT.sub(lambda _: f"\x00{next(parts)}\x00", text)
    for secret, noun in sorted(hidden, key=lambda pair: -len(pair[0])):
        if secret:
            text = text.replace(secret, noun)
    text = _FILE_URL.sub(PATH_NOUN, text)
    text = without_credentials(text)
    text = _PATH.sub(PATH_NOUN, _QUOTED.sub(PATH_NOUN, text))
    text = _TWICE.sub(r"\1", _COMMIT.sub(r"\1", text))
    text = _HELD.sub(lambda match: names[int(match.group(1))], text)
    if len(text) > MAX_SENTENCE:
        text = text[:MAX_SENTENCE].rsplit(" ", 1)[0].rstrip(".,;:")
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."

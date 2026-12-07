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
_TOKEN = re.compile(
    r"\b(?:gh[pousr]_|github_pat_)\w+|\beyJ[\w-]+\.[\w-]+\.[\w-]+|(?i:bearer\s+)[\w.~+/=-]+|\bAKIA[0-9A-Z]{16}\b|\bsk-[\w-]{20,}"
)
_QUERY = re.compile(r"(?i)([?&](?:access_token|token|key|secret|password|sig|signature)=)[^&\s]*")
_FILE_URL = re.compile(r"file://\S*")
_QUOTED = re.compile(r"""(['"])(?:~[\w.-]*)?/[^'"]*\1""")
_PATH = re.compile(
    r"(?<![\w/])\.{1,2}(?:/[\w.@+~%-]+)+/?|(?<![\w/.])(?!//)(?:~[\w.-]*)?(?:/[\w.@+~%-]+)+/?|(?<![\w/.])~[\w.-]*/"
)
_TWICE = re.compile(r"\b(" + "|".join(_NOUNS) + r")(?:\s*(?:and\s+|,\s*)?\1)+")


def without_credentials(text: str) -> str:
    """`text` with each URL credential, token and secret query value removed or marked."""
    return _QUERY.sub(r"\1[redacted]", _TOKEN.sub("[redacted]", _USERINFO.sub("", text)))


def sentence(error: Exception, hidden: tuple[tuple[str, str], ...] = ()) -> str:
    """One line a person can read.

    Each `hidden` pair is a string to remove and the noun that stands in for it.
    """
    text = " ".join(str(error).split())
    for secret, noun in sorted(hidden, key=lambda pair: -len(pair[0])):
        if secret:
            text = text.replace(secret, noun)
    text = _FILE_URL.sub(PATH_NOUN, text)
    text = without_credentials(text)
    text = _PATH.sub(PATH_NOUN, _QUOTED.sub(PATH_NOUN, text))
    text = _TWICE.sub(r"\1", _COMMIT.sub(r"\1", text))
    if len(text) > MAX_SENTENCE:
        text = text[:MAX_SENTENCE].rsplit(" ", 1)[0].rstrip(".,;:")
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."

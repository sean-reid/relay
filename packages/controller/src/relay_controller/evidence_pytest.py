"""The report pytest writes: a closing line when the session ends, and a junit file on request.

A run that exits 0 from `os._exit` leaves no closing line, but so does `-qq` or `-p no:terminal`,
which a config file can add. Only a second run that also writes a junit file settles it: that file
is written at the end of every session, whatever the terminal prints.
"""

import re
from collections.abc import Sequence

MARKER = "relay-junit-written"
SCRIPT = (
    'f=$(mktemp) || exit $?; "$@" --junitxml="$f"; code=$?; '
    f'if [ -s "$f" ]; then echo {MARKER}; fi; rm -f "$f"; exit $code'
)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
CLOSING = re.compile(
    r"^(?:=+ )?(?:no tests ran|\d+ [\w ]+?(?:, \d+ [\w ]+?)*) in \d+\.\d\ds(?: \(\d+:\d\d:\d\d\))?"
    r"(?: =+)?$",
    re.MULTILINE,
)
NO_SESSION = ("--version", "--help", "--markers")


def known(args: Sequence[str]) -> bool:
    """Whether a session is expected: not after `--`, where a flag would be a path, and not
    when an option only prints information, in which case no junit file is written."""
    for word in args:
        if word == "--":
            return False
        if not word.startswith("-"):
            continue
        if word.startswith("--"):
            if word.partition("=")[0] in NO_SESSION:
                return False
        elif "h" in word or "V" in word:
            return False
    return True


def closed(text: str) -> bool:
    """Whether the log shows a line pytest prints when its session ends."""
    return CLOSING.search(ANSI.sub("", text).replace("\r", "")) is not None


def with_junit(argv: Sequence[str]) -> tuple[str, ...]:
    """`argv` run under a shell that notes whether pytest wrote its junit file."""
    return ("sh", "-c", SCRIPT, "sh", *argv)


def incomplete(text: str) -> str | None:
    """What the second run lacks when it passed and pytest did not write its junit file."""
    if MARKER in text.split():
        return None
    return "pytest passed without a closing line, and a second run wrote no junit report"

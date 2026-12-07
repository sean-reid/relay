"""The report pytest writes: a closing line when the session ends, and a junit file on request.

A run that exits 0 from `os._exit` leaves no closing line, but so does `-qq` or `-p no:terminal`,
which a config file can add. Only a second run that also writes a junit file settles it: that file
is written at the end of every session, whatever the terminal prints.
"""

import os
import re
from collections.abc import Sequence

MARKER = "relay-junit-written"
SCRIPT = (
    'f=$(mktemp) || exit $?; "$@" --junitxml="$f"; code=$?; '
    f'if [ -s "$f" ]; then echo; echo {MARKER}; fi; rm -f "$f"; exit $code'
)
PROGRAMS = ("pytest", "py.test")
PYTHONS = re.compile(r"python[0-9.]*")
UV_FLAGS = frozenset(
    {"--frozen", "--locked", "--no-sync", "--offline", "--isolated", "--no-project", "--no-dev"}
)
UV_VALUED = frozenset({"--with", "--extra", "--group", "--package", "--python", "-p"})
ANSI = re.compile(r"\x1b\[[0-9;]*m")
CLOSING = re.compile(
    r"^(?:=+ )?(?:no tests ran|\d+ [\w ]+?(?:, \d+ [\w ]+?)*) in \d+\.\d\ds(?: \(\d+:\d\d:\d\d\))?"
    r"(?: =+)?$",
    re.MULTILINE,
)
EXIT_BANNER = re.compile(r"^!+ _pytest\.outcomes\.Exit: .* !+$", re.MULTILINE)
NO_SESSION = ("--version", "--help", "--markers")


def _after_module(argv: Sequence[str]) -> tuple[str, ...] | None:
    if len(argv) >= 3 and PYTHONS.fullmatch(os.path.basename(argv[0])):
        return tuple(argv[3:]) if argv[1] == "-m" and argv[2] in PROGRAMS else None
    return None


def arguments(argv: Sequence[str]) -> tuple[str, ...] | None:
    """What follows pytest when pytest itself is the program: argv[0], or `python -m pytest`,
    either one directly or after `uv run` and options whose effect is known; else None."""
    if not argv:
        return None
    first = os.path.basename(argv[0])
    if first in PROGRAMS:
        return tuple(argv[1:])
    if (found := _after_module(argv)) is not None:
        return found
    if first != "uv" or argv[1:2] != ("run",):
        return None
    at = 2
    while at < len(argv):
        word = argv[at]
        if word in UV_VALUED:
            at += 2
        elif word in UV_FLAGS:
            at += 1
        else:
            break
    rest = argv[at:]
    if rest[:1] and os.path.basename(rest[0]) in PROGRAMS:
        return tuple(rest[1:])
    return _after_module(rest)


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
    """Whether the log shows a line pytest prints when its session ends, or when `pytest.exit` ends
    it before the junit file would be written."""
    clean = ANSI.sub("", text).replace("\r", "")
    return CLOSING.search(clean) is not None or EXIT_BANNER.search(clean) is not None


def with_junit(argv: Sequence[str]) -> tuple[str, ...]:
    """`argv` run under a shell that notes whether pytest wrote its junit file."""
    return ("sh", "-c", SCRIPT, "sh", *argv)


def incomplete(text: str) -> str | None:
    """What the second run lacks when it passed and pytest did not write its junit file."""
    if MARKER in text:
        return None
    return "pytest passed without a closing line, and a second run wrote no junit report"

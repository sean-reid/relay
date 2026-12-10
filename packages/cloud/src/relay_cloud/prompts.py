"""Talking to the owner. Every question has a flag, and only a terminal can answer one."""

import os
import re
import sys
import unicodedata
from collections.abc import Callable

from relay_cloud.errors import CloudError

EMAIL = re.compile("^[^@\\s\ud800-\udfff]+@[^@\\s\ud800-\udfff]+\\.[^@\\s\ud800-\udfff]+\\Z")
MONEY = re.compile(r"^[0-9]{1,9}([.][0-9]{1,9})?\Z")
REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]\Z")
PREFIX = re.compile(r"^(?!.*(?:aws|amazon|cognito))[a-z][a-z0-9-]{1,10}[a-z0-9]\Z")
LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
DOMAIN = re.compile(rf"^(?=.{{0,64}}\Z)(?![0-9.]+\Z)(?:|(?:{LABEL}[.])+{LABEL})\Z")
DEFAULT_MONTH_LIMIT = "5"


def _gone() -> None:
    """The terminal is gone. Later writes, and the flush when the interpreter exits, would fail
    again and end the process with a status of its own, so output goes nowhere from here on."""
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115
    sys.stderr = open(os.devnull, "w")  # noqa: SIM115


def clean(text: str) -> str:
    """Text from AWS, the API, GitHub or a state is not trusted with a terminal: control and
    format characters (an escape sequence, a bidirectional override) become a question mark, and
    only the line break and the tab stay."""
    return "".join(
        "?" if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co") and c not in "\n\t" else c
        for c in text
    )


def say(text: str = "") -> None:
    """Prints, and carries on when the terminal is gone."""
    try:
        print(clean(text), flush=True)
    except (OSError, ValueError):
        _gone()


def warn(text: str) -> None:
    try:
        print(clean(text), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        _gone()


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def ask(
    label: str,
    flag: str,
    pattern: re.Pattern[str],
    problem: str,
    *,
    given: str | None,
    default: str | None = None,
    read: Callable[[str], str] = input,
) -> str:
    if given is not None:
        if not pattern.match(given):
            raise CloudError(f"{flag} {given!r} is not valid: {problem}.")
        return given
    if not interactive():
        if default:
            return default
        raise CloudError(f"I need {flag}. Pass it, or run me in a terminal and I'll ask.")
    suffix = f" [{default}]" if default else ""
    while True:
        answer = read(f"{label}{suffix}: ").strip() or (default or "")
        if pattern.match(answer):
            return answer
        say(f"  That is not valid: {problem}.")


def confirm(read: Callable[[str], str] = input) -> bool:
    """True only when the owner types yes at a terminal."""
    if not interactive():
        raise CloudError(
            "There is no terminal to type yes in, so I stopped before changing anything. "
            "Run me in a terminal."
        )
    try:
        return read("Type yes to go ahead: ").strip() == "yes"
    except EOFError:
        return False


def yes_or_no(question: str, read: Callable[[str], str] = input) -> bool:
    """The answer to a question at a terminal: no unless it starts with y."""
    try:
        return read(question).strip().lower().startswith("y")
    except EOFError:
        return False


def confirm_account(account: str, given: str | None, read: Callable[[str], str] = input) -> bool:
    """True only when the account number is typed at a terminal, or passed with the flag."""
    if given is not None:
        return given.strip() == account
    if not interactive():
        raise CloudError(
            "There is no terminal to answer in. Pass --confirm-account with the account number."
        )
    try:
        return read(f"Type the account number {account} to go ahead: ").strip() == account
    except EOFError:
        return False

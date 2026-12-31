"""How many GitHub tokens an hour the token function issues, `--github-hourly-limit`."""

import re

from relay_cloud.errors import CloudError
from relay_cloud.prices import Worker
from relay_cloud.settings import DEFAULT_HOURLY_LIMIT
from relay_domain.commandline import from_checkout

FLAG = "--github-hourly-limit"
DEFAULT, MIN, MAX = DEFAULT_HOURLY_LIMIT, 1, 60
WHOLE = re.compile(r"[0-9]+")


def parse(text: str | None) -> int | None:
    """The number the flag was given, or None when it was not. Refuses anything but a whole
    number from 1 to 60, before anything is read or built."""
    if text is None:
        return None
    found = text.strip()
    if not WHOLE.fullmatch(found) or not MIN <= int(found) <= MAX:
        raise CloudError(
            f"{FLAG} {text!r} is not a whole number from {MIN} to {MAX}. Pass a number in that "
            "range. I changed nothing."
        )
    return int(found)


def settle(given: str | None, stored: int) -> int:
    """The limit to apply: the flag, else the stored one."""
    asked = parse(given)
    return stored if asked is None else asked


def require_token_function(worker: Worker | None, given: str | None) -> None:
    """The token function belongs to the worker, so an install without one has no limit to set."""
    if worker is None and given is not None:
        raise CloudError(
            "This install has no worker machine, so it has no token function to limit. I "
            f"changed nothing. `{from_checkout('cloud up')}` adds a worker, and takes the same flag."
        )


def change(was: int, now: int) -> str:
    return f"{was} -> {now} an hour"

"""Which repositories' runs are sent to the classification service for advice, and how many an
owner may send a day."""

import re
from dataclasses import dataclass

from relay_cloud.errors import CloudError

FLAG = "--advice-repository"
CLEAR_FLAG = "--clear-advice-repositories"
ALL_FLAG = "--advice-all-repositories"
NO_ALL_FLAG = "--no-advice-all-repositories"
EXCLUDE_FLAG = "--no-advice-repository"
CLEAR_EXCLUDED_FLAG = "--clear-no-advice-repositories"
LIMIT_FLAG = "--advice-daily-limit"
DEFAULT_DAILY_LIMIT = 500
NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Scope:
    """What an install asks about besides its list: every repository or not, the ones never asked,
    and the daily limit of an owner."""

    all_repositories: bool = False
    excluded: tuple[str, ...] = ()
    daily_limit: int = DEFAULT_DAILY_LIMIT


UNSET = Scope()


@dataclass(frozen=True)
class Given:
    """What the flags said, as typed."""

    names: tuple[str, ...] = ()
    clear: bool = False
    all_repositories: bool | None = None
    excluded: tuple[str, ...] = ()
    clear_excluded: bool = False
    daily_limit: str | None = None

    @property
    def any(self) -> bool:
        return self != Given()


def _split(values: list[str] | None) -> tuple[str, ...]:
    names = tuple(part.strip() for value in values or () for part in value.split(","))
    return tuple(name for name in names if name)


def given(
    values: list[str] | None,
    clear: bool,
    all_repositories: bool | None = None,
    excluded: list[str] | None = None,
    clear_excluded: bool = False,
    daily_limit: str | None = None,
) -> Given:
    return Given(
        _split(values), clear, all_repositories, _split(excluded), clear_excluded, daily_limit
    )


def validate(flags: Given) -> None:
    """Refuses a name that is not owner/name, and a limit that is not a whole number, before
    anything is read or built."""
    for flag, names in ((FLAG, flags.names), (EXCLUDE_FLAG, flags.excluded)):
        for name in names:
            if not NAME.fullmatch(name):
                raise CloudError(
                    f"{flag} {name!r} is not owner/name, such as sean-reid/relay. "
                    "I changed nothing."
                )
    if flags.daily_limit is not None and not re.fullmatch(r"[0-9]{1,9}", flags.daily_limit):
        raise CloudError(
            f"{LIMIT_FLAG} {flags.daily_limit!r} is not a whole number, zero or more. "
            "I changed nothing."
        )


def _added(names: tuple[str, ...], stored: list[str] | tuple[str, ...]) -> list[str]:
    found = list(stored)
    seen = {name.casefold() for name in found}
    for name in names:
        if name.casefold() not in seen:
            seen.add(name.casefold())
            found.append(name)
    return found


def settle(flags: Given, stored: list[str]) -> list[str]:
    """The list to apply: the stored one, emptied by the clear flag, then with each named
    repository added once."""
    return _added(flags.names, [] if flags.clear else stored)


def settle_scope(flags: Given, stored: Scope) -> Scope:
    """The scope to apply: the stored one, with what the flags changed."""
    return Scope(
        stored.all_repositories if flags.all_repositories is None else flags.all_repositories,
        tuple(_added(flags.excluded, () if flags.clear_excluded else stored.excluded)),
        stored.daily_limit if flags.daily_limit is None else int(flags.daily_limit),
    )


def text(names: list[str] | tuple[str, ...]) -> str:
    return ", ".join(names) if names else "none"


def every(scope: Scope) -> str:
    if not scope.all_repositories:
        return "Advice is recorded only for the listed repositories."
    less = f", except {text(scope.excluded)}" if scope.excluded else ""
    return f"Advice is recorded for every repository{less}."


def changes(scope: Scope, was: Scope) -> list[tuple[str, str]]:
    """What differs between two scopes, as a label and what to say under it."""
    found = []
    every_changed = scope.all_repositories != was.all_repositories
    if every_changed or (scope.all_repositories and scope.excluded != was.excluded):
        found.append(("Advice", every(scope)))
    if scope.excluded != was.excluded:
        found.append(("Never asked", f"{text(was.excluded)} -> {text(scope.excluded)}"))
    if scope.daily_limit != was.daily_limit:
        said = f"{was.daily_limit} -> {scope.daily_limit} an owner a day"
        found.append(("Advice limit", said))
    return found


def lines(scope: Scope, was: Scope) -> list[str]:
    """What the `up` screen says about the scope, nothing for an install that sets none."""
    found = []
    if scope.all_repositories or was.all_repositories:
        found.append(every(scope))
    if not scope.all_repositories and (scope.excluded or was.excluded):
        found.append(f"Never asked for advice: {text(scope.excluded)}.")
    if scope.daily_limit != DEFAULT_DAILY_LIMIT or was.daily_limit != scope.daily_limit:
        found.append(f"Advice asks: at most {scope.daily_limit} an owner a day.")
    return found

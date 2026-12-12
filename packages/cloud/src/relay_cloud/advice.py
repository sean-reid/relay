"""The repositories whose runs are sent to the classification service for advice."""

import re
from dataclasses import dataclass

from relay_cloud.errors import CloudError

FLAG = "--advice-repository"
CLEAR_FLAG = "--clear-advice-repositories"
NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Given:
    """What the flags said, as typed."""

    names: tuple[str, ...] = ()
    clear: bool = False

    @property
    def any(self) -> bool:
        return bool(self.names) or self.clear


def given(values: list[str] | None, clear: bool) -> Given:
    names = tuple(part.strip() for value in values or () for part in value.split(","))
    return Given(tuple(name for name in names if name), clear)


def validate(flags: Given) -> None:
    """Refuses a name that is not owner/name, before anything is read or built."""
    for name in flags.names:
        if not NAME.fullmatch(name):
            raise CloudError(
                f"{FLAG} {name!r} is not owner/name, such as sean-reid/relay. I changed nothing."
            )


def settle(flags: Given, stored: list[str]) -> list[str]:
    """The list to apply: the stored one, emptied by the clear flag, then with each named
    repository added once."""
    found = [] if flags.clear else list(stored)
    seen = {name.casefold() for name in found}
    for name in flags.names:
        if name.casefold() not in seen:
            seen.add(name.casefold())
            found.append(name)
    return found


def text(names: list[str] | tuple[str, ...]) -> str:
    return ", ".join(names) if names else "none"

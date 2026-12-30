"""What the owner's phone is told, and how a service says it did not take it."""

from dataclasses import dataclass

MAX_REPLY = 65536
MIN_RETRY_AFTER = 1
MAX_RETRY_AFTER = 3600


@dataclass(frozen=True)
class OptionLink:
    """One answer the phone can tap: the text of the choice and the full URL that confirms it."""

    label: str
    url: str


@dataclass(frozen=True)
class Notice:
    """What the owner's phone is told. `link` is a full URL; `options` are one link for each
    choice, for a service that may show the choices. When `link` is signed, `page` is the plain
    address of the same question, for a service that may not be given the signed one."""

    title: str
    body: str
    urgent: bool = False
    link: str | None = None
    options: tuple[OptionLink, ...] = ()
    page: str | None = None


class UndeliveredError(Exception):
    """A service did not take a message. `permanent` means sending it again fails the same way.

    The text never holds a credential or what the service said back.
    """

    def __init__(
        self, message: str, *, retry_after: float | None = None, permanent: bool = False
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.permanent = permanent


def retry_after_seconds(header: str | None) -> float | None:
    """The wait in seconds the header asks for, 1 to 3600; anything else is no hint."""
    raw = (header or "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) <= 4:
        seconds = int(raw)
        if MIN_RETRY_AFTER <= seconds <= MAX_RETRY_AFTER:
            return float(seconds)
    return None

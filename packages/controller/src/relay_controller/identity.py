"""Who relay's own commits are authored and committed as."""

import argparse
import os
import re
from dataclasses import dataclass

SHAPES = (
    "relay <relay@localhost.invalid> or <slug>[bot] <<digits>+<slug>[bot]@users.noreply.github.com>"
)
_PARTS = re.compile(r"(?P<name>[^<>\r\n]+) <(?P<email>[^<>\r\n]+)>")
_BOT = re.compile(r"(?P<slug>[a-z0-9-]{1,39})\[bot\]")
_BOT_EMAIL = re.compile(r"[0-9]+\+(?P<slug>[a-z0-9-]{1,39})\[bot\]@users\.noreply\.github\.com")


class IdentityError(ValueError):
    pass


@dataclass(frozen=True)
class CommitIdentity:
    name: str
    email: str

    def __post_init__(self) -> None:
        if (self.name, self.email) == ("relay", "relay@localhost.invalid"):
            return
        name, email = _BOT.fullmatch(self.name), _BOT_EMAIL.fullmatch(self.email)
        if not name or not email or name["slug"] != email["slug"]:
            raise IdentityError(f"{self} is not a commit identity relay accepts: use {SHAPES}")

    def __str__(self) -> str:
        return f"{self.name} <{self.email}>"

    @classmethod
    def parse(cls, text: str) -> "CommitIdentity":
        found = _PARTS.fullmatch(text)
        if not found:
            raise IdentityError(f"{text!r} is not NAME <EMAIL>: use {SHAPES}")
        return cls(found["name"], found["email"])


PLACEHOLDER = CommitIdentity("relay", "relay@localhost.invalid")


def identity_argument(text: str) -> CommitIdentity:
    try:
        return CommitIdentity.parse(text)
    except IdentityError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def add_commit_as(parser: argparse.ArgumentParser) -> None:
    default = PLACEHOLDER
    if given := os.environ.get("RELAY_COMMIT_AS"):
        try:
            default = CommitIdentity.parse(given)
        except IdentityError as error:
            parser.error(f"RELAY_COMMIT_AS: {error}")
    parser.add_argument(
        "--commit-as",
        metavar="NAME <EMAIL>",
        type=identity_argument,
        default=default,
        help=f"author and committer of the commits relay makes: {SHAPES} "
        "(default: $RELAY_COMMIT_AS, else the placeholder)",
    )

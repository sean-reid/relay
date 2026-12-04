"""What an export is made of: limits, errors, interned terms, and the strict reading of one line.

Both exports are read into one shared interner, so two terms are equal exactly when their
interned ids are equal, whatever order or numbering either export used. Binder names and binder
info are not part of a term. Standard library only.
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

MAX_BYTES = 512 << 20
MAX_LINE_BYTES = 4 << 20
MAX_RECORDS = 10_000_000
MAX_CONSTANTS = 500_000
MAX_LITERAL_CHARS = 1 << 20
MAX_NAME_PARTS = 256
MAX_NUMBER = 1 << 62
FORMAT_VERSION = "3.1.0"
CANONICAL_META = (
    b'{"meta":{"exporter":{"name":"lean4export","version":"3.1.0"},'
    b'"format":{"version":"3.1.0"},"lean":{"githash":"611c117bfaf7b7ae1cfcf246ce6fba31e8f509e9",'
    b'"version":"4.36.0"}}}\n'
)
NAMED_AXIOMS = ("sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler")
BINDER_INFOS = {"default", "implicit", "strictImplicit", "instImplicit"}
SAFETIES = {"unsafe", "safe", "partial"}
QUOT_KINDS = {"type", "ctor", "lift", "ind"}
INTEGER = re.compile(r"-?(?:0|[1-9][0-9]*)", re.ASCII)
NATURAL = re.compile(r"0|[1-9][0-9]*", re.ASCII)
LEVELS = {"succ", "max", "imax", "param"}
EXPRESSIONS = {"bvar", "sort", "const", "app", "lam", "forallE", "letE", "proj", "natVal", "strVal"}
DECLARATIONS = {"axiom", "def", "thm", "opaque", "quot", "inductive"}

TYPE_KEYS = {
    "name",
    "levelParams",
    "type",
    "numParams",
    "numIndices",
    "all",
    "ctors",
    "numNested",
    "isRec",
    "isReflexive",
    "isUnsafe",
}
CTOR_KEYS = {
    "name",
    "levelParams",
    "type",
    "induct",
    "cidx",
    "numParams",
    "numFields",
    "isUnsafe",
}
REC_KEYS = {
    "name",
    "levelParams",
    "type",
    "all",
    "numParams",
    "numIndices",
    "numMotives",
    "numMinors",
    "rules",
    "k",
    "isUnsafe",
}


class ExportError(Exception):
    """The text is not a well-formed export, or is over a limit."""


class TooLargeError(ExportError):
    """Over a limit. `what` is the one hit: bytes, line, records or constants."""

    def __init__(self, message: str, what: str = "bytes") -> None:
        super().__init__(message)
        self.what = what


class TrustedSideError(Exception):
    """The trusted export does not hold what was asked of it. Not the candidate's fault."""


class Interner:
    """Gives equal keys equal numbers, and remembers each key by its number."""

    def __init__(self) -> None:
        self._ids: dict[tuple[Any, ...], int] = {}
        self.keys: list[tuple[Any, ...]] = []

    def get(self, key: tuple[Any, ...]) -> int:
        found = self._ids.get(key)
        if found is None:
            found = self._ids[key] = len(self.keys)
            self.keys.append(key)
        return found


def intern_name(interner: Interner, parts: Iterable[str | int]) -> int:
    """The id of the name made of `parts`, text or numbers, the way the reader numbers names."""
    name = interner.get(("name",))
    for part in parts:
        if isinstance(part, str):
            name = interner.get(("name", name, "s", part))
        else:
            name = interner.get(("name", name, "n", part))
    return name


@dataclass(frozen=True)
class Entry:
    """One constant. `sig` is everything about it; `stmt` is what a theorem claims, without its
    proof. `roots` are the expressions that define it, `links` the constants it belongs with.
    `unsafe` marks what the kernel does not vouch for, and `block` holds the type names of the
    inductive record a constructor, recursor or type came in."""

    kind: str
    sig: tuple[Any, ...]
    roots: tuple[int, ...]
    links: tuple[int, ...]
    stmt: tuple[Any, ...] = ()
    unsafe: bool = False
    block: tuple[int, ...] = ()


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in items:
        if key in found:
            raise ExportError("a key appears twice in a record")
        found[key] = value
    return found


def _constant(_text: str) -> Any:
    raise ExportError("a number is not finite")


def _float(_text: str) -> Any:
    raise ExportError("a number is not an integer")


def _integer(text: str) -> int:
    if not INTEGER.fullmatch(text):
        raise ExportError("a number is not written in ASCII digits")
    return int(text)


def decode(line: bytes) -> dict[str, Any]:
    """One line as a JSON object, strictly."""
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ExportError("a line is not UTF-8") from error
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_constant=_constant,
            parse_float=_float,
            parse_int=_integer,
        )
    except (ValueError, RecursionError) as error:
        raise ExportError("a line is not JSON") from error
    if not isinstance(value, dict):
        raise ExportError("a line is not an object")
    return value


def as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < MAX_NUMBER:
        raise ExportError("a number is out of range")
    return value


def as_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ExportError("a flag is not true or false")
    return value


def as_text(value: object, limit: int = MAX_LINE_BYTES) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ExportError("a text is missing or too long")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ExportError("a text is not valid Unicode") from error
    return value


def as_word(value: object, allowed: set[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ExportError("a word is not one the format has")
    return value


def as_shape(value: object, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != keys:
        raise ExportError("a record has the wrong fields")
    return value


def as_list(value: object, limit: int = 1 << 20) -> list[Any]:
    if not isinstance(value, list) or len(value) > limit:
        raise ExportError("a list is missing or too long")
    return value

"""Read lean4export text strictly and compare two exports. Standard library only.

An export holds names, universe levels, expressions and declarations, each numbered in the order
it appears and referring only to earlier numbers. Both exports are read into one shared interner,
so two terms are equal exactly when their interned ids are equal, whatever order or numbering
either export used. Binder names and binder info are not part of a term.

Input is hostile and the reader is strict: each line is UTF-8 and one JSON object whose keys are
exactly those of its kind, with no duplicate key, no float, NaN or Infinity, and no digit that
is not ASCII. Every violation raises ExportError, nothing is read recursively, and what is
accepted can be written back in one canonical form for a second reader to judge.
"""

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, BinaryIO

MAX_BYTES = 256 << 20
MAX_LINE_BYTES = 4 << 20
MAX_RECORDS = 20_000_000
MAX_CONSTANTS = 500_000
MAX_LITERAL_CHARS = 1 << 20
MAX_NAME_PARTS = 256
MAX_NUMBER = 1 << 62
NAMED_AXIOMS = ("sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler")
BINDER_INFOS = {"default", "implicit", "strictImplicit", "instImplicit"}
SAFETIES = {"unsafe", "safe", "partial"}
QUOT_KINDS = {"type", "ctor", "lift", "ind"}
INTEGER = re.compile(r"-?(?:0|[1-9][0-9]*)", re.ASCII)
NATURAL = re.compile(r"0|[1-9][0-9]*", re.ASCII)
LEVELS = {"succ", "max", "imax", "param"}
EXPRESSIONS = {"bvar", "sort", "const", "app", "lam", "forallE", "letE", "proj", "natVal", "strVal"}
DECLARATIONS = {"axiom", "def", "thm", "opaque", "quot", "inductive"}
NEW_KINDS = {"def", "thm", "opaque", "inductive", "ctor", "rec"}


class ExportError(Exception):
    """The text is not a well-formed export, or is over a limit."""


class TooLargeError(ExportError):
    pass


class ReferenceProblem(Exception):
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
    proof. `roots` are the expressions that define it, `links` the constants it belongs with."""

    kind: str
    sig: tuple[Any, ...]
    roots: tuple[int, ...]
    links: tuple[int, ...]
    stmt: tuple[Any, ...] = ()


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


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < MAX_NUMBER:
        raise ExportError("a number is out of range")
    return value


def _bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ExportError("a flag is not true or false")
    return value


def _text(value: object, limit: int = MAX_LINE_BYTES) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ExportError("a text is missing or too long")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ExportError("a text is not valid Unicode") from error
    return value


def _word(value: object, allowed: set[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ExportError("a word is not one the format has")
    return value


def _shape(value: object, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != keys:
        raise ExportError("a record has the wrong fields")
    return value


def _list(value: object, limit: int = 1 << 20) -> list[Any]:
    if not isinstance(value, list) or len(value) > limit:
        raise ExportError("a list is missing or too long")
    return value


class Export:
    def __init__(self, interner: Interner) -> None:
        self.interner = interner
        anonymous = interner.get(("name",))
        self.names = [anonymous]
        self.text = {anonymous: ""}
        self._depth = {anonymous: 0}
        self._named = {anonymous}
        self.levels = [interner.get(("zero",))]
        self._leveled = {self.levels[0]}
        self.exprs: list[int] = []
        self._expressed: set[int] = set()
        self.consts: dict[int, Entry] = {}

    def parts(self, name: int) -> list[str | int]:
        """The parts of a name, text or numbers, from the first."""
        found: list[str | int] = []
        keys = self.interner.keys
        while len(keys[name]) > 1:
            found.append(keys[name][3])
            name = keys[name][1]
        return found[::-1]

    def _name(self, index: object) -> int:
        position = _int(index)
        if position >= len(self.names):
            raise ExportError("a name refers to one not yet defined")
        return self.names[position]

    def _level(self, index: object) -> int:
        position = _int(index)
        if position >= len(self.levels):
            raise ExportError("a level refers to one not yet defined")
        return self.levels[position]

    def _expr(self, index: object) -> int:
        position = _int(index)
        if position >= len(self.exprs):
            raise ExportError("an expression refers to one not yet defined")
        return self.exprs[position]

    def _names(self, value: object) -> tuple[int, ...]:
        return tuple(self._name(item) for item in _list(value))

    def _add_name(self, record: dict[str, Any]) -> None:
        if _int(record["in"]) != len(self.names):
            raise ExportError("names are not numbered in order")
        if record.keys() == {"in", "str"}:
            body = _shape(record["str"], {"pre", "str"})
            parent = self._name(body["pre"])
            part: str | int = _text(body["str"])
            made = self.interner.get(("name", parent, "s", part))
        elif record.keys() == {"in", "num"}:
            body = _shape(record["num"], {"pre", "i"})
            parent = self._name(body["pre"])
            part = _int(body["i"])
            made = self.interner.get(("name", parent, "n", part))
        else:
            raise ExportError("a name is neither text nor a number")
        if made in self._named:
            raise ExportError("a name is declared twice")
        depth = self._depth[parent] + 1
        if depth > MAX_NAME_PARTS:
            raise ExportError("a name has too many parts")
        self._named.add(made)
        self._depth[made] = depth
        before = self.text[parent]
        self.text[made] = f"{before}.{part}" if before else str(part)
        self.names.append(made)

    def _add_level(self, record: dict[str, Any]) -> None:
        if _int(record["il"]) != len(self.levels):
            raise ExportError("levels are not numbered in order")
        kinds = record.keys() - {"il"}
        if len(kinds) != 1 or not kinds <= LEVELS:
            raise ExportError("an unknown kind of level")
        (tag,) = kinds
        if tag == "succ":
            key: tuple[Any, ...] = ("succ", self._level(record["succ"]))
        elif tag == "param":
            key = ("param", self._name(record["param"]))
        else:
            pair = _list(record[tag], 2)
            if len(pair) != 2:
                raise ExportError("a level has the wrong number of parts")
            key = (tag, self._level(pair[0]), self._level(pair[1]))
        made = self.interner.get(key)
        if made in self._leveled:
            raise ExportError("a level is declared twice")
        self._leveled.add(made)
        self.levels.append(made)

    def _add_expr(self, record: dict[str, Any]) -> None:
        if _int(record["ie"]) != len(self.exprs):
            raise ExportError("expressions are not numbered in order")
        kinds = record.keys() - {"ie"}
        if len(kinds) != 1 or not kinds <= EXPRESSIONS:
            raise ExportError("an unknown kind of expression")
        (tag,) = kinds
        made = self.interner.get(self._expr_key(tag, record[tag]))
        if made in self._expressed:
            raise ExportError("an expression is declared twice")
        self._expressed.add(made)
        self.exprs.append(made)

    def _binder(self, tag: str, value: object) -> tuple[Any, ...]:
        body = _shape(value, {"name", "type", "body", "binderInfo"})
        self._name(body["name"])
        _word(body["binderInfo"], BINDER_INFOS)
        return (tag, self._expr(body["type"]), self._expr(body["body"]))

    def _expr_key(self, tag: str, value: Any) -> tuple[Any, ...]:
        if tag == "bvar":
            return ("bvar", _int(value))
        if tag == "sort":
            return ("sort", self._level(value))
        if tag == "const":
            body = _shape(value, {"name", "us"})
            levels = tuple(self._level(item) for item in _list(body["us"]))
            return ("const", self._name(body["name"]), levels)
        if tag == "app":
            body = _shape(value, {"fn", "arg"})
            return ("app", self._expr(body["fn"]), self._expr(body["arg"]))
        if tag in ("lam", "forallE"):
            return self._binder(tag, value)
        if tag == "letE":
            body = _shape(value, {"name", "type", "value", "body", "nondep"})
            self._name(body["name"])
            _bool(body["nondep"])
            return (
                "let",
                self._expr(body["type"]),
                self._expr(body["value"]),
                self._expr(body["body"]),
            )
        if tag == "proj":
            body = _shape(value, {"typeName", "idx", "struct"})
            return (
                "proj",
                self._name(body["typeName"]),
                _int(body["idx"]),
                self._expr(body["struct"]),
            )
        digits = _text(value, MAX_LITERAL_CHARS)
        if tag == "natVal":
            if not NATURAL.fullmatch(digits):
                raise ExportError("a number literal is malformed")
            return ("nat", digits)
        return ("str", digits)

    def _register(self, name: int, entry: Entry) -> None:
        if name in self.consts:
            raise ExportError("a constant is declared twice")
        if len(self.consts) >= MAX_CONSTANTS:
            raise TooLargeError("the export declares too many constants")
        self.consts[name] = entry

    def _head(self, body: dict[str, Any]) -> tuple[int, tuple[int, ...], int]:
        name = self._name(body["name"])
        return name, self._names(body["levelParams"]), self._expr(body["type"])

    def _add_decl(self, record: dict[str, Any]) -> None:
        if len(record) != 1 or not record.keys() <= DECLARATIONS:
            raise ExportError("a record is of no known kind")
        ((kind, value),) = record.items()
        if kind == "inductive":
            self._add_inductive(_shape(value, {"types", "ctors", "recs"}))
        elif kind == "axiom":
            body = _shape(value, {"name", "levelParams", "type", "isUnsafe"})
            name, params, type_ = self._head(body)
            sig = (kind, params, type_, _bool(body["isUnsafe"]))
            self._register(name, Entry(kind, sig, (type_,), ()))
        elif kind == "quot":
            body = _shape(value, {"name", "levelParams", "type", "kind"})
            name, params, type_ = self._head(body)
            sig = (kind, params, type_, _word(body["kind"], QUOT_KINDS))
            self._register(name, Entry(kind, sig, (type_,), ()))
        elif kind == "def":
            keys = {"name", "levelParams", "type", "value", "hints", "safety", "all"}
            body = _shape(value, keys)
            name, params, type_ = self._head(body)
            value_ = self._expr(body["value"])
            sig = (
                kind,
                params,
                type_,
                value_,
                self._hints(body["hints"]),
                _word(body["safety"], SAFETIES),
                self._names(body["all"]),
            )
            self._register(name, Entry(kind, sig, (type_, value_), ()))
        elif kind == "opaque":
            keys = {"name", "levelParams", "type", "value", "all", "isUnsafe"}
            body = _shape(value, keys)
            name, params, type_ = self._head(body)
            value_ = self._expr(body["value"])
            sig = (
                kind,
                params,
                type_,
                value_,
                self._names(body["all"]),
                _bool(body["isUnsafe"]),
            )
            self._register(name, Entry(kind, sig, (type_, value_), ()))
        else:
            body = _shape(value, {"name", "levelParams", "type", "value", "all"})
            name, params, type_ = self._head(body)
            value_ = self._expr(body["value"])
            everything = self._names(body["all"])
            stmt = (kind, params, type_, everything)
            sig = (*stmt, value_)
            self._register(name, Entry(kind, sig, (type_, value_), (), stmt))

    def _hints(self, value: object) -> Any:
        if isinstance(value, str):
            return _word(value, {"opaque", "abbrev"})
        return ("regular", _int(_shape(value, {"regular"})["regular"]))

    def _add_inductive(self, body: dict[str, Any]) -> None:
        recs = _list(body["recs"])
        rec_names = tuple(self._name(_shape_name(item)) for item in recs)
        type_keys = {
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
        for item in _list(body["types"]):
            spec = _shape(item, type_keys)
            name, params, type_ = self._head(spec)
            ctors = self._names(spec["ctors"])
            sig = (
                "inductive",
                params,
                type_,
                _int(spec["numParams"]),
                _int(spec["numIndices"]),
                self._names(spec["all"]),
                ctors,
                _int(spec["numNested"]),
                _bool(spec["isRec"]),
                _bool(spec["isReflexive"]),
                _bool(spec["isUnsafe"]),
            )
            self._register(name, Entry("inductive", sig, (type_,), (*ctors, *rec_names)))
        ctor_keys = {
            "name",
            "levelParams",
            "type",
            "induct",
            "cidx",
            "numParams",
            "numFields",
            "isUnsafe",
        }
        for item in _list(body["ctors"]):
            spec = _shape(item, ctor_keys)
            name, params, type_ = self._head(spec)
            inductive = self._name(spec["induct"])
            sig = (
                "ctor",
                params,
                type_,
                inductive,
                _int(spec["cidx"]),
                _int(spec["numParams"]),
                _int(spec["numFields"]),
                _bool(spec["isUnsafe"]),
            )
            self._register(name, Entry("ctor", sig, (type_,), (inductive,)))
        for item in recs:
            self._add_recursor(item)

    def _add_recursor(self, item: object) -> None:
        keys = {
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
        spec = _shape(item, keys)
        name, params, type_ = self._head(spec)
        rules = []
        for rule in _list(spec["rules"]):
            part = _shape(rule, {"ctor", "nfields", "rhs"})
            rules.append((self._name(part["ctor"]), _int(part["nfields"]), self._expr(part["rhs"])))
        everything = self._names(spec["all"])
        sig = (
            "rec",
            params,
            type_,
            everything,
            _int(spec["numParams"]),
            _int(spec["numIndices"]),
            _int(spec["numMotives"]),
            _int(spec["numMinors"]),
            tuple(rules),
            _bool(spec["k"]),
            _bool(spec["isUnsafe"]),
        )
        roots = (type_, *(rule[2] for rule in rules))
        self._register(name, Entry("rec", sig, roots, (*everything, *(r[0] for r in rules))))

    def add_line(self, record: dict[str, Any]) -> None:
        if "in" in record:
            self._add_name(record)
        elif "il" in record:
            self._add_level(record)
        elif "ie" in record:
            self._add_expr(record)
        else:
            self._add_decl(record)

    def closure(self, exprs: Iterable[int], names: Iterable[int] = ()) -> tuple[set[int], set[int]]:
        """The constants that `exprs` and `names` depend on, all the way down, and those of
        them this export does not declare."""
        keys = self.interner.keys
        seen_exprs: set[int] = set()
        found: set[int] = set()
        missing: set[int] = set()
        pending_names = list(names)
        pending_exprs = list(exprs)
        while pending_exprs or pending_names:
            while pending_names:
                name = pending_names.pop()
                if name in found or name in missing:
                    continue
                entry = self.consts.get(name)
                if entry is None:
                    missing.add(name)
                    continue
                found.add(name)
                pending_exprs.extend(entry.roots)
                pending_names.extend(entry.links)
            while pending_exprs:
                expr = pending_exprs.pop()
                if expr in seen_exprs:
                    continue
                seen_exprs.add(expr)
                key = keys[expr]
                tag = key[0]
                if tag == "const":
                    pending_names.append(key[1])
                elif tag in ("app", "lam", "forallE", "let"):
                    pending_exprs.extend(key[1:])
                elif tag == "proj":
                    pending_names.append(key[1])
                    pending_exprs.append(key[3])
        return found, missing


def _shape_name(item: object) -> object:
    if not isinstance(item, dict) or "name" not in item:
        raise ExportError("a record lacks its name")
    return item["name"]


def _lines(source: Iterable[bytes], max_bytes: int) -> Iterator[bytes]:
    total = 0
    for line in source:
        total += len(line)
        if total > max_bytes:
            raise TooLargeError("the export is over the size limit")
        if len(line) > MAX_LINE_BYTES:
            raise TooLargeError("a line of the export is over the size limit")
        yield line


def _meta(record: dict[str, Any]) -> None:
    meta = _shape(_shape(record, {"meta"})["meta"], {"exporter", "format", "lean"})
    _shape(meta["exporter"], {"name", "version"})
    _shape(meta["lean"], {"githash", "version"})
    version = _text(_shape(meta["format"], {"version"})["version"], 64)
    if version.split(".")[0] != "3":
        raise ExportError("the export is not in format 3")


def _canonical(record: dict[str, Any]) -> bytes:
    text = json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return text.encode("ascii") + b"\n"


def parse(
    source: Iterable[bytes],
    interner: Interner,
    max_bytes: int = MAX_BYTES,
    canonical: BinaryIO | None = None,
) -> Export:
    """Read an export from lines of bytes; a first line that is not the format's meta is refused.

    With `canonical`, every accepted record is written there in one fixed form.
    """
    export = Export(interner)
    count = 0
    for number, line in enumerate(_lines(source, max_bytes)):
        if not line.strip():
            continue
        count += 1
        if count > MAX_RECORDS:
            raise TooLargeError("the export has too many records")
        record = decode(line)
        if number == 0:
            _meta(record)
        else:
            export.add_line(record)
        if canonical is not None:
            canonical.write(_canonical(record))
    if count == 0:
        raise ExportError("the export is empty")
    return export


def read(
    path: str,
    interner: Interner,
    max_bytes: int = MAX_BYTES,
    canonical: str | None = None,
) -> Export:
    with open(path, "rb") as handle:
        if canonical is None:
            return parse(handle, interner, max_bytes)
        with open(canonical, "wb") as out:
            return parse(handle, interner, max_bytes, out)


def _axiom_line(candidate: Export, reference: Export, allowed: set[str]) -> str:
    bad = set()
    for name, entry in candidate.consts.items():
        if entry.kind != "axiom":
            continue
        text = candidate.text[name]
        theirs = reference.consts.get(name)
        genuine = theirs is not None and theirs.sig == entry.sig
        if text not in allowed or not genuine:
            bad.add(text if text in NAMED_AXIOMS and genuine else "other")
    return ",".join(sorted(bad)) if bad else "ok"


def check_targets(reference: Export, targets: list[int]) -> None:
    """Raises ReferenceProblem unless the reference declares every target as a closed theorem."""
    for target in targets:
        entry = reference.consts.get(target)
        if entry is None or entry.kind != "thm":
            raise ReferenceProblem("the reference lacks a target theorem")
    if reference.closure([reference.consts[t].roots[0] for t in targets])[1]:
        raise ReferenceProblem("the reference export is not closed")


def compare(
    reference: Export, candidate: Export, targets: list[int], allowed: Iterable[str]
) -> dict[str, str]:
    """The result of every property that needs only the two exports; `reference` is trusted.

    A target is a theorem the reference declares. The candidate must declare a theorem of the
    same name and statement. `reference` must hold every candidate constant the trusted
    environment has, and each of those must be identical in the candidate, an axiom included.
    A constant the trusted environment lacks may be added if it is a definition, a theorem, an
    opaque constant or an inductive type, but never an axiom or a quotient. Raises
    ReferenceProblem when the reference itself is unfit.
    """
    check_targets(reference, targets)
    statements = [reference.consts[target].roots[0] for target in targets]
    needed, _ = reference.closure(statements)
    targeted = set(targets)
    kind, statement, declarations = "ok", "ok", "ok"
    for target in targets:
        mine = candidate.consts.get(target)
        if mine is None or mine.kind != "thm":
            kind = "not_a_theorem"
        elif mine.stmt != reference.consts[target].stmt:
            statement = "changed"
    for name in needed - targeted:
        theirs = candidate.consts.get(name)
        if theirs is None or theirs.sig != reference.consts[name].sig:
            declarations = "changed"
    for name, entry in candidate.consts.items():
        if name in targeted:
            continue
        trusted = reference.consts.get(name)
        if trusted is None:
            if entry.kind not in NEW_KINDS:
                declarations = "changed"
        elif trusted.sig != entry.sig:
            declarations = "changed"
    return {
        "kind": kind,
        "statement": statement,
        "declarations": declarations,
        "axioms": _axiom_line(candidate, reference, set(allowed)),
    }

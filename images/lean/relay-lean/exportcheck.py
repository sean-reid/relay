"""Read lean4export text and compare two exports. Standard library only.

An export holds names, universe levels, expressions and declarations, each numbered in the order
it appears and referring only to earlier numbers. Both exports are read into one shared interner,
so two terms are equal exactly when their interned ids are equal, whatever order or numbering
either export used. Binder names and binder info are not part of a term. Input is hostile: every
violation raises ExportError, and nothing is read recursively.
"""

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

MAX_BYTES = 1 << 30
MAX_LINE_BYTES = 4 << 20
MAX_RECORDS = 40_000_000
MAX_LITERAL_CHARS = 1 << 20
MAX_NAME_PARTS = 256
NAMED_AXIOMS = ("sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler")


class ExportError(Exception):
    """The text is not a well-formed export, or is over a limit."""


class TooLargeError(ExportError):
    pass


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


@dataclass(frozen=True)
class Entry:
    """One constant: `sig` says what it is, `roots` are the expressions that define it, and
    `links` are the constants it belongs with (constructors, recursors, the type they build)."""

    kind: str
    sig: tuple[Any, ...]
    roots: tuple[int, ...]
    links: tuple[int, ...]


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 1 << 62:
        raise ExportError("a number is out of range")
    return value


def _bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ExportError("a flag is not true or false")
    return value


def _field(record: dict[str, Any], key: str) -> Any:
    if key not in record:
        raise ExportError(f"a record lacks {key}")
    return record[key]


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExportError("a record is not an object")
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
        self.levels = [interner.get(("zero",))]
        self.exprs: list[int] = []
        self.consts: dict[int, Entry] = {}
        self._by_text: dict[str, int] = {}

    def find(self, text: str) -> int | None:
        """The constant a name written out in full refers to, if this export declares it."""
        return self._by_text.get(text)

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

    def _add_name(self, record: dict[str, Any], body: dict[str, Any], kind: str) -> None:
        if _int(record["in"]) != len(self.names):
            raise ExportError("names are not numbered in order")
        parent = self._name(_field(body, "pre"))
        if kind == "str":
            part = _field(body, "str")
            if not isinstance(part, str) or len(part) > MAX_LINE_BYTES:
                raise ExportError("a name part is not text")
            key: tuple[Any, ...] = ("name", parent, "s", part)
            shown = part
        else:
            number = _int(_field(body, "i"))
            key = ("name", parent, "n", number)
            shown = str(number)
        made = self.interner.get(key)
        depth = self._depth[parent] + 1
        if depth > MAX_NAME_PARTS:
            raise ExportError("a name has too many parts")
        self._depth[made] = depth
        before = self.text[parent]
        self.text.setdefault(made, f"{before}.{shown}" if before else shown)
        self.names.append(made)

    def _add_level(self, record: dict[str, Any]) -> None:
        if _int(record["il"]) != len(self.levels):
            raise ExportError("levels are not numbered in order")
        if "succ" in record:
            key: tuple[Any, ...] = ("succ", self._level(record["succ"]))
        elif "max" in record or "imax" in record:
            tag = "max" if "max" in record else "imax"
            pair = _list(record[tag], 2)
            if len(pair) != 2:
                raise ExportError("a level has the wrong number of parts")
            key = (tag, self._level(pair[0]), self._level(pair[1]))
        elif "param" in record:
            key = ("param", self._name(record["param"]))
        else:
            raise ExportError("an unknown kind of level")
        self.levels.append(self.interner.get(key))

    def _add_expr(self, record: dict[str, Any]) -> None:
        if _int(record["ie"]) != len(self.exprs):
            raise ExportError("expressions are not numbered in order")
        self.exprs.append(self.interner.get(self._expr_key(record)))

    def _expr_key(self, record: dict[str, Any]) -> tuple[Any, ...]:
        if "bvar" in record:
            return ("bvar", _int(record["bvar"]))
        if "sort" in record:
            return ("sort", self._level(record["sort"]))
        if "const" in record:
            body = _object(record["const"])
            levels = tuple(self._level(item) for item in _list(_field(body, "us")))
            return ("const", self._name(_field(body, "name")), levels)
        if "app" in record:
            body = _object(record["app"])
            return ("app", self._expr(_field(body, "fn")), self._expr(_field(body, "arg")))
        for tag in ("lam", "forallE"):
            if tag in record:
                body = _object(record[tag])
                kept = self._expr(_field(body, "type")), self._expr(_field(body, "body"))
                return (tag, *kept)
        if "letE" in record:
            body = _object(record["letE"])
            return (
                "let",
                self._expr(_field(body, "type")),
                self._expr(_field(body, "value")),
                self._expr(_field(body, "body")),
            )
        if "proj" in record:
            body = _object(record["proj"])
            return (
                "proj",
                self._name(_field(body, "typeName")),
                _int(_field(body, "idx")),
                self._expr(_field(body, "struct")),
            )
        if "natVal" in record:
            digits = record["natVal"]
            if (
                not isinstance(digits, str)
                or not digits.isdigit()
                or len(digits) > MAX_LITERAL_CHARS
            ):
                raise ExportError("a number literal is malformed")
            return ("nat", digits)
        if "strVal" in record:
            text = record["strVal"]
            if not isinstance(text, str) or len(text) > MAX_LITERAL_CHARS:
                raise ExportError("a string literal is malformed")
            return ("str", text)
        raise ExportError("an unknown kind of expression")

    def _register(self, name: int, entry: Entry) -> None:
        if name in self.consts:
            raise ExportError("a constant is declared twice")
        self.consts[name] = entry
        self._by_text.setdefault(self.text[name], name)

    def _head(self, body: dict[str, Any]) -> tuple[int, tuple[int, ...], int]:
        name = self._name(_field(body, "name"))
        return name, self._names(_field(body, "levelParams")), self._expr(_field(body, "type"))

    def _add_decl(self, record: dict[str, Any]) -> None:
        kinds = [k for k in ("axiom", "def", "thm", "opaque", "quot", "inductive") if k in record]
        if len(kinds) != 1:
            raise ExportError("a record is of no known kind")
        kind = kinds[0]
        body = _object(record[kind])
        if kind == "inductive":
            self._add_inductive(body)
            return
        name, params, type_ = self._head(body)
        if kind == "axiom":
            entry = Entry(
                kind, (kind, params, type_, _bool(_field(body, "isUnsafe"))), (type_,), ()
            )
        elif kind == "thm":
            self._expr(_field(body, "value"))
            entry = Entry(kind, (kind, params, type_), (type_,), ())
        elif kind == "quot":
            quot = _field(body, "kind")
            if not isinstance(quot, str):
                raise ExportError("a quotient kind is not text")
            entry = Entry(kind, (kind, params, type_, quot), (type_,), ())
        elif kind == "def":
            value = self._expr(_field(body, "value"))
            safety = _field(body, "safety")
            if not isinstance(safety, str):
                raise ExportError("a safety is not text")
            entry = Entry(kind, (kind, params, type_, value, safety), (type_, value), ())
        else:
            value = self._expr(_field(body, "value"))
            unsafe = _bool(_field(body, "isUnsafe"))
            entry = Entry(kind, (kind, params, type_, value, unsafe), (type_, value), ())
        self._register(name, entry)

    def _add_inductive(self, body: dict[str, Any]) -> None:
        recs = _list(_field(body, "recs"))
        rec_names = tuple(self._name(_object(item).get("name")) for item in recs)
        for item in _list(_field(body, "types")):
            spec = _object(item)
            name, params, type_ = self._head(spec)
            ctors = self._names(_field(spec, "ctors"))
            sig = (
                "inductive",
                params,
                type_,
                _int(_field(spec, "numParams")),
                _int(_field(spec, "numIndices")),
                self._names(_field(spec, "all")),
                ctors,
                _int(_field(spec, "numNested")),
                _bool(_field(spec, "isRec")),
                _bool(_field(spec, "isReflexive")),
                _bool(_field(spec, "isUnsafe")),
            )
            self._register(name, Entry("inductive", sig, (type_,), (*ctors, *rec_names)))
        for item in _list(_field(body, "ctors")):
            spec = _object(item)
            name, params, type_ = self._head(spec)
            inductive = self._name(_field(spec, "induct"))
            sig = (
                "ctor",
                params,
                type_,
                inductive,
                _int(_field(spec, "cidx")),
                _int(_field(spec, "numParams")),
                _int(_field(spec, "numFields")),
                _bool(_field(spec, "isUnsafe")),
            )
            self._register(name, Entry("ctor", sig, (type_,), (inductive,)))
        for item in recs:
            self._add_recursor(_object(item))

    def _add_recursor(self, spec: dict[str, Any]) -> None:
        name, params, type_ = self._head(spec)
        rules = []
        for rule in _list(_field(spec, "rules")):
            part = _object(rule)
            rules.append(
                (
                    self._name(_field(part, "ctor")),
                    _int(_field(part, "nfields")),
                    self._expr(_field(part, "rhs")),
                )
            )
        everything = self._names(_field(spec, "all"))
        sig = (
            "rec",
            params,
            type_,
            everything,
            _int(_field(spec, "numParams")),
            _int(_field(spec, "numIndices")),
            _int(_field(spec, "numMotives")),
            _int(_field(spec, "numMinors")),
            tuple(rules),
            _bool(_field(spec, "k")),
            _bool(_field(spec, "isUnsafe")),
        )
        roots = (type_, *(rule[2] for rule in rules))
        self._register(name, Entry("rec", sig, roots, (*everything, *(r[0] for r in rules))))

    def add_line(self, record: dict[str, Any]) -> None:
        if "in" in record:
            kind = "str" if "str" in record else "num" if "num" in record else ""
            if not kind:
                raise ExportError("a name is neither text nor a number")
            self._add_name(record, _object(record[kind]), kind)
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
                elif tag == "app" or tag in ("lam", "forallE") or tag == "let":
                    pending_exprs.extend(key[1:])
                elif tag == "proj":
                    pending_names.append(key[1])
                    pending_exprs.append(key[3])
        return found, missing


def _lines(source: Iterable[bytes], max_bytes: int) -> Iterator[bytes]:
    total = 0
    for line in source:
        total += len(line)
        if total > max_bytes:
            raise TooLargeError("the export is over the size limit")
        if len(line) > MAX_LINE_BYTES:
            raise TooLargeError("a line of the export is over the size limit")
        yield line


def parse(source: Iterable[bytes], interner: Interner, max_bytes: int = MAX_BYTES) -> Export:
    """Read an export from lines of bytes; a first line that is not the format's meta is refused."""
    export = Export(interner)
    count = 0
    for number, line in enumerate(_lines(source, max_bytes)):
        if not line.strip():
            continue
        count += 1
        if count > MAX_RECORDS:
            raise TooLargeError("the export has too many records")
        try:
            record = json.loads(line)
        except (ValueError, RecursionError) as error:
            raise ExportError("a line is not JSON") from error
        if not isinstance(record, dict):
            raise ExportError("a line is not an object")
        if number == 0:
            _meta(record)
            continue
        export.add_line(record)
    if count == 0:
        raise ExportError("the export is empty")
    return export


def _meta(record: dict[str, Any]) -> None:
    meta = _object(record.get("meta"))
    version = _object(meta.get("format")).get("version")
    if not isinstance(version, str) or version.split(".")[0] != "3":
        raise ExportError("the export is not in format 3")


def read(path: str, interner: Interner, max_bytes: int = MAX_BYTES) -> Export:
    with open(path, "rb") as handle:
        return parse(handle, interner, max_bytes)


def _axiom_line(export: Export, allowed: set[str]) -> str:
    bad = sorted(
        {
            export.text[name] if export.text[name] in NAMED_AXIOMS else "other"
            for name, entry in export.consts.items()
            if entry.kind == "axiom" and export.text[name] not in allowed
        }
    )
    return ",".join(bad) if bad else "ok"


def compare(
    reference: Export, candidate: Export, targets: list[str], allowed: Iterable[str]
) -> dict[str, str]:
    """The result of every property that needs only the two exports; `reference` is trusted.

    A target is a theorem the reference declares. The candidate must declare a theorem of the
    same name and type, and every constant its type depends on must be declared in the candidate
    with the same kind, level parameters, type and value, inductive types with their
    constructors and recursors.
    """
    ids = []
    for target in targets:
        found = reference.find(target)
        entry = None if found is None else reference.consts.get(found)
        if found is None or entry is None or entry.kind != "thm":
            raise ExportError(f"the reference has no theorem {target}")
        ids.append(found)
    kind, statement = "ok", "ok"
    for name in ids:
        mine = candidate.consts.get(name)
        if mine is None or mine.kind != "thm":
            kind = "not_a_theorem"
        elif mine.sig != reference.consts[name].sig:
            statement = "changed"
    statements = [reference.consts[name].roots[0] for name in ids]
    needed, absent = reference.closure(statements)
    if absent:
        raise ExportError("the reference export is not closed")
    declarations = "ok"
    for name in needed:
        theirs = candidate.consts.get(name)
        if theirs is None or theirs.sig != reference.consts[name].sig:
            declarations = "changed"
            break
    return {
        "kind": kind,
        "statement": statement,
        "declarations": declarations,
        "axioms": _axiom_line(candidate, set(allowed)),
    }


def declared_axioms(export: Export) -> list[str]:
    return sorted(
        export.text[name] for name, entry in export.consts.items() if entry.kind == "axiom"
    )

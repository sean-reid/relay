"""Read lean4export text into an Export, strictly, and write back what was accepted.

Each line is UTF-8 and one JSON object whose keys are exactly those of its kind. Names, levels,
expressions and declarations are numbered in the order they appear and refer only to what came
before; a constant may only be used once it is declared, or by the inductive record that
declares it. Every violation raises ExportError, nothing is read recursively, and what is
accepted can be written back in one canonical form for a second reader to judge.
"""

import json
from collections.abc import Iterable, Iterator
from typing import Any, BinaryIO

from exportmodel import (
    BINDER_INFOS,
    CANONICAL_META,
    CTOR_KEYS,
    DECLARATIONS,
    EXPRESSIONS,
    FORMAT_VERSION,
    LEVELS,
    MAX_BYTES,
    MAX_CONSTANTS,
    MAX_LINE_BYTES,
    MAX_LITERAL_CHARS,
    MAX_NAME_PARTS,
    MAX_RECORDS,
    NATURAL,
    QUOT_KINDS,
    REC_KEYS,
    SAFETIES,
    TYPE_KEYS,
    Entry,
    ExportError,
    Interner,
    TooLargeError,
    as_bool,
    as_int,
    as_list,
    as_shape,
    as_text,
    as_word,
    decode,
)


class Export:
    def __init__(self, interner: Interner) -> None:
        self.interner = interner
        anonymous = interner.get(("name",))
        self.names = [anonymous]
        self._depth = {anonymous: 0}
        self._named = {anonymous}
        self.levels = [interner.get(("zero",))]
        self._leveled = {self.levels[0]}
        self.exprs: list[int] = []
        self._expressed: set[int] = set()
        self._clean: set[int] = set()
        self.consts: dict[int, Entry] = {}
        self.records = 0

    def parts(self, name: int) -> list[str | int]:
        """The parts of a name, text or numbers, from the first."""
        found: list[str | int] = []
        keys = self.interner.keys
        while len(keys[name]) > 1:
            found.append(keys[name][3])
            name = keys[name][1]
        return found[::-1]

    def text_of(self, name: int) -> str:
        """The parts of a name joined with dots. Two names can print alike."""
        return ".".join(str(part) for part in self.parts(name))

    def _name(self, index: object) -> int:
        position = as_int(index)
        if position >= len(self.names):
            raise ExportError("a name refers to one not yet defined")
        return self.names[position]

    def _level(self, index: object) -> int:
        position = as_int(index)
        if position >= len(self.levels):
            raise ExportError("a level refers to one not yet defined")
        return self.levels[position]

    def _expr(self, index: object) -> int:
        position = as_int(index)
        if position >= len(self.exprs):
            raise ExportError("an expression refers to one not yet defined")
        return self.exprs[position]

    def _names(self, value: object) -> tuple[int, ...]:
        return tuple(self._name(item) for item in as_list(value))

    def _add_name(self, record: dict[str, Any]) -> None:
        if as_int(record["in"]) != len(self.names):
            raise ExportError("names are not numbered in order")
        if record.keys() == {"in", "str"}:
            body = as_shape(record["str"], {"pre", "str"})
            parent = self._name(body["pre"])
            made = self.interner.get(("name", parent, "s", as_text(body["str"])))
        elif record.keys() == {"in", "num"}:
            body = as_shape(record["num"], {"pre", "i"})
            parent = self._name(body["pre"])
            made = self.interner.get(("name", parent, "n", as_int(body["i"])))
        else:
            raise ExportError("a name is neither text nor a number")
        if made in self._named:
            raise ExportError("a name is declared twice")
        depth = self._depth[parent] + 1
        if depth > MAX_NAME_PARTS:
            raise ExportError("a name has too many parts")
        self._named.add(made)
        self._depth[made] = depth
        self.names.append(made)

    def _add_level(self, record: dict[str, Any]) -> None:
        if as_int(record["il"]) != len(self.levels):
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
            pair = as_list(record[tag], 2)
            if len(pair) != 2:
                raise ExportError("a level has the wrong number of parts")
            key = (tag, self._level(pair[0]), self._level(pair[1]))
        made = self.interner.get(key)
        if made in self._leveled:
            raise ExportError("a level is declared twice")
        self._leveled.add(made)
        self.levels.append(made)

    def _add_expr(self, record: dict[str, Any]) -> None:
        if as_int(record["ie"]) != len(self.exprs):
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
        body = as_shape(value, {"name", "type", "body", "binderInfo"})
        self._name(body["name"])
        as_word(body["binderInfo"], BINDER_INFOS)
        return (tag, self._expr(body["type"]), self._expr(body["body"]))

    def _expr_key(self, tag: str, value: Any) -> tuple[Any, ...]:
        if tag == "bvar":
            return ("bvar", as_int(value))
        if tag == "sort":
            return ("sort", self._level(value))
        if tag == "const":
            body = as_shape(value, {"name", "us"})
            levels = tuple(self._level(item) for item in as_list(body["us"]))
            return ("const", self._name(body["name"]), levels)
        if tag == "app":
            body = as_shape(value, {"fn", "arg"})
            return ("app", self._expr(body["fn"]), self._expr(body["arg"]))
        if tag in ("lam", "forallE"):
            return self._binder(tag, value)
        if tag == "letE":
            body = as_shape(value, {"name", "type", "value", "body", "nondep"})
            self._name(body["name"])
            as_bool(body["nondep"])
            return (
                "let",
                self._expr(body["type"]),
                self._expr(body["value"]),
                self._expr(body["body"]),
            )
        if tag == "proj":
            body = as_shape(value, {"typeName", "idx", "struct"})
            return (
                "proj",
                self._name(body["typeName"]),
                as_int(body["idx"]),
                self._expr(body["struct"]),
            )
        digits = as_text(value, MAX_LITERAL_CHARS)
        if tag == "natVal":
            if not NATURAL.fullmatch(digits):
                raise ExportError("a number literal is malformed")
            return ("nat", digits)
        return ("str", digits)

    def _use(self, exprs: Iterable[int], allowed: set[int]) -> None:
        """Refuse an expression that uses a constant not declared yet, other than `allowed`."""
        keys = self.interner.keys
        seen: set[int] = set()
        stack = [expr for expr in exprs if expr not in self._clean]
        while stack:
            expr = stack.pop()
            if expr in seen or expr in self._clean:
                continue
            seen.add(expr)
            key = keys[expr]
            tag = key[0]
            if tag in ("const", "proj"):
                if key[1] not in self.consts and key[1] not in allowed:
                    raise ExportError("a constant is used before it is declared")
                if tag == "proj":
                    stack.append(key[3])
            elif tag in ("app", "lam", "forallE", "let"):
                stack.extend(key[1:])
        self._clean |= seen

    def _register(self, name: int, entry: Entry) -> None:
        if name in self.consts:
            raise ExportError("a constant is declared twice")
        if len(self.consts) >= MAX_CONSTANTS:
            raise TooLargeError("the export declares too many constants", "constants")
        self.consts[name] = entry

    def _head(self, body: dict[str, Any]) -> tuple[int, tuple[int, ...], int]:
        name = self._name(body["name"])
        return name, self._names(body["levelParams"]), self._expr(body["type"])

    def _simple(
        self,
        kind: str,
        name: int,
        sig: tuple[Any, ...],
        roots: tuple[int, ...],
        unsafe: bool = False,
    ) -> None:
        self._use(roots, set())
        stmt = sig[:4] if kind == "thm" else ()
        self._register(name, Entry(kind, sig, roots, (), stmt, unsafe))

    def _add_decl(self, record: dict[str, Any]) -> None:
        if len(record) != 1 or not record.keys() <= DECLARATIONS:
            raise ExportError("a record is of no known kind")
        ((kind, value),) = record.items()
        sig: tuple[Any, ...]
        if kind == "inductive":
            self._add_inductive(as_shape(value, {"types", "ctors", "recs"}))
        elif kind == "axiom":
            body = as_shape(value, {"name", "levelParams", "type", "isUnsafe"})
            name, params, type_ = self._head(body)
            unsafe = as_bool(body["isUnsafe"])
            self._simple(kind, name, (kind, params, type_, unsafe), (type_,), unsafe)
        elif kind == "quot":
            body = as_shape(value, {"name", "levelParams", "type", "kind"})
            name, params, type_ = self._head(body)
            sig = (kind, params, type_, as_word(body["kind"], QUOT_KINDS))
            self._simple(kind, name, sig, (type_,))
        elif kind == "def":
            keys = {"name", "levelParams", "type", "value", "hints", "safety", "all"}
            body = as_shape(value, keys)
            name, params, type_ = self._head(body)
            value_ = self._expr(body["value"])
            safety = as_word(body["safety"], SAFETIES)
            hints = self._hints(body["hints"])
            sig = (kind, params, type_, value_, hints, safety, self._names(body["all"]))
            self._simple(kind, name, sig, (type_, value_), safety != "safe")
        elif kind == "opaque":
            keys = {"name", "levelParams", "type", "value", "all", "isUnsafe"}
            body = as_shape(value, keys)
            name, params, type_ = self._head(body)
            value_ = self._expr(body["value"])
            unsafe = as_bool(body["isUnsafe"])
            sig = (kind, params, type_, value_, self._names(body["all"]), unsafe)
            self._simple(kind, name, sig, (type_, value_), unsafe)
        else:
            body = as_shape(value, {"name", "levelParams", "type", "value", "all"})
            name, params, type_ = self._head(body)
            value_ = self._expr(body["value"])
            sig = (kind, params, type_, self._names(body["all"]), value_)
            self._simple(kind, name, sig, (type_, value_))

    def _hints(self, value: object) -> Any:
        if isinstance(value, str):
            return as_word(value, {"opaque", "abbrev"})
        return ("regular", as_int(as_shape(value, {"regular"})["regular"]))

    def _add_inductive(self, body: dict[str, Any]) -> None:
        types = as_list(body["types"])
        ctors = as_list(body["ctors"])
        recs = as_list(body["recs"])
        block = tuple(self._name(_named(item)) for item in types)
        every = {
            *block,
            *(self._name(_named(item)) for item in ctors),
            *(self._name(_named(item)) for item in recs),
        }
        pending: list[tuple[int, Entry]] = []
        for item in types:
            pending.append(self._inductive_type(item, block, every))
        for item in ctors:
            pending.append(self._constructor(item, block, every))
        for item in recs:
            pending.append(self._recursor(item, block, every))
        for name, entry in pending:
            self._register(name, entry)

    def _inductive_type(
        self, item: object, block: tuple[int, ...], every: set[int]
    ) -> tuple[int, Entry]:
        keys = TYPE_KEYS
        spec = as_shape(item, keys)
        name, params, type_ = self._head(spec)
        self._use((type_,), every)
        ctors = self._names(spec["ctors"])
        unsafe = as_bool(spec["isUnsafe"])
        sig = (
            "inductive",
            params,
            type_,
            as_int(spec["numParams"]),
            as_int(spec["numIndices"]),
            self._names(spec["all"]),
            ctors,
            as_int(spec["numNested"]),
            as_bool(spec["isRec"]),
            as_bool(spec["isReflexive"]),
            unsafe,
        )
        entry = Entry("inductive", sig, (type_,), ctors, (), unsafe, block)
        return name, entry

    def _constructor(
        self, item: object, block: tuple[int, ...], every: set[int]
    ) -> tuple[int, Entry]:
        keys = CTOR_KEYS
        spec = as_shape(item, keys)
        name, params, type_ = self._head(spec)
        self._use((type_,), every)
        inductive = self._name(spec["induct"])
        if inductive not in block:
            raise ExportError("a constructor belongs to a type its record does not declare")
        unsafe = as_bool(spec["isUnsafe"])
        sig = (
            "ctor",
            params,
            type_,
            inductive,
            as_int(spec["cidx"]),
            as_int(spec["numParams"]),
            as_int(spec["numFields"]),
            unsafe,
        )
        return name, Entry("ctor", sig, (type_,), (inductive,), (), unsafe, block)

    def _recursor(self, item: object, block: tuple[int, ...], every: set[int]) -> tuple[int, Entry]:
        keys = REC_KEYS
        spec = as_shape(item, keys)
        name, params, type_ = self._head(spec)
        rules = []
        for rule in as_list(spec["rules"]):
            part = as_shape(rule, {"ctor", "nfields", "rhs"})
            rules.append(
                (self._name(part["ctor"]), as_int(part["nfields"]), self._expr(part["rhs"]))
            )
        everything = self._names(spec["all"])
        if not set(everything) <= set(block):
            raise ExportError("a recursor belongs to types its record does not declare")
        roots = (type_, *(rule[2] for rule in rules))
        self._use(roots, every)
        unsafe = as_bool(spec["isUnsafe"])
        sig = (
            "rec",
            params,
            type_,
            everything,
            as_int(spec["numParams"]),
            as_int(spec["numIndices"]),
            as_int(spec["numMotives"]),
            as_int(spec["numMinors"]),
            tuple(rules),
            as_bool(spec["k"]),
            unsafe,
        )
        links = (*everything, *(r[0] for r in rules))
        return name, Entry("rec", sig, roots, links, (), unsafe, block)

    def add_line(self, record: dict[str, Any]) -> None:
        if "in" in record:
            self._add_name(record)
        elif "il" in record:
            self._add_level(record)
        elif "ie" in record:
            self._add_expr(record)
        else:
            self._add_decl(record)


def _named(item: object) -> object:
    if not isinstance(item, dict) or "name" not in item:
        raise ExportError("a record lacks its name")
    return item["name"]


def _lines(source: Iterable[bytes], max_bytes: int) -> Iterator[bytes]:
    total = 0
    for line in source:
        total += len(line)
        if total >= max_bytes:
            raise TooLargeError("the export is over the size limit")
        if len(line) > MAX_LINE_BYTES:
            raise TooLargeError("a line of the export is over the size limit", "line")
        yield line


def _bounded(handle: BinaryIO) -> Iterator[bytes]:
    """The lines of `handle`, none longer than one byte over MAX_LINE_BYTES in memory."""
    while line := handle.readline(MAX_LINE_BYTES + 1):
        yield line


def _meta(record: dict[str, Any]) -> None:
    meta = as_shape(as_shape(record, {"meta"})["meta"], {"exporter", "format", "lean"})
    as_shape(meta["exporter"], {"name", "version"})
    as_shape(meta["lean"], {"githash", "version"})
    version = as_text(as_shape(meta["format"], {"version"})["version"], 64)
    if version != FORMAT_VERSION:
        raise ExportError("the export is not in the format this checker reads")


def _canonical(record: dict[str, Any]) -> bytes:
    text = json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    return text.encode("ascii") + b"\n"


def parse(
    source: Iterable[bytes],
    interner: Interner,
    max_bytes: int = MAX_BYTES,
    canonical: BinaryIO | None = None,
) -> Export:
    """Read an export from lines of bytes. The first line that is not blank must be the meta
    line, in the one format version this checker reads.

    With `canonical`, the accepted records are written there, behind a fixed meta line.
    """
    export = Export(interner)
    count = 0
    for line in _lines(source, max_bytes):
        if not line.strip():
            continue
        count += 1
        export.records = count
        if count >= MAX_RECORDS:
            raise TooLargeError("the export has too many records", "records")
        record = decode(line)
        if count == 1:
            _meta(record)
            if canonical is not None:
                canonical.write(CANONICAL_META)
            continue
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
            return parse(_bounded(handle), interner, max_bytes)
        with open(canonical, "wb") as out:
            return parse(_bounded(handle), interner, max_bytes, out)

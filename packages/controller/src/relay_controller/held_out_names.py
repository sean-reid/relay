"""The test names a held-out check's own files declare, read from their stored copies."""

import json
import posixpath
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from relay_controller.evidence_lean import arguments as lean_arguments
from relay_controller.expected_files import MAX_FILE_BYTES, MAX_FILES
from relay_controller.expected_go import names_in as go_names
from relay_controller.expected_lean import names_in as lean_names
from relay_controller.expected_node import EXTENSIONS, declared_names_in
from relay_controller.expected_node import names_in as node_names
from relay_controller.expected_pytest import names_in as pytest_names
from relay_controller.expected_rust import names_in as rust_names
from relay_controller.runners import Runner, invocation
from relay_domain.acceptance import CheckDefinition

MAX_NAMES = 10_000
MAX_TEMPLATES = 200
MIN_TEMPLATE_CHARS = 3
PLACEHOLDER = re.compile(r"%%|%[sdifjoOp#]|\$[A-Za-z_][\w.]*|\$\d+")
ARROW = " \u203a "
SEPARATORS = {Runner.PYTEST: "::", Runner.VITEST: " > ", Runner.PLAYWRIGHT: ARROW}
FORBIDDEN_BEFORE = {Runner.CARGO: "::"}

Literal = tuple[str, int, tuple[str, ...]]
Entry = Literal
Template = tuple[tuple[str, ...], int, bool, bool, tuple[str, ...]]


class Tier(NamedTuple):
    """Texts a log line is searched for. A name that follows `separator` after a path must be in
    one of the `groups` of its entry, and one that follows `forbidden` is another test's. A
    template is literal parts with anything between them."""

    separator: str
    literals: tuple[Literal, ...]
    templates: tuple[Template, ...]
    forbidden: str = ""


@dataclass(frozen=True)
class Declared:
    """What the worker may be told is failing: `shown` lines the controller wrote, in the order
    the files declare them, and `tiers` of texts to find, the first tier with a hit deciding."""

    shown: tuple[str, ...]
    tiers: tuple[Tier, ...]


class Name(NamedTuple):
    qualified: str
    bare: str
    group: str
    table: bool = False
    aliases: tuple[str, ...] = ()


def _source(path: Path) -> str | None:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        return None if len(data) > MAX_FILE_BYTES else data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _lean_name(name: str) -> Name:
    """A Lean test name; the report line holds it as a JSON string."""
    encoded = json.dumps(name)[1:-1]
    return Name(name, name, "", aliases=(encoded,) if encoded != name else ())


def _in_file(runner: Runner, landing: str, source: str, lean: bool) -> list[Name]:
    """The names `source` declares, each with its qualified and its bare text; the same text
    when a name has no qualified form."""
    if lean:
        return [_lean_name(n) for n in lean_names(source)] if landing.endswith(".lean") else []
    if runner is Runner.GO and landing.endswith("_test.go"):
        return [Name(n, n, landing) for n in go_names(source, certain=False)]
    if runner is Runner.CARGO and landing.endswith(".rs"):
        return [Name(n, n, landing) for n in rust_names(source, certain=False)]
    if runner is Runner.PYTEST and landing.endswith(".py"):
        return [Name(f"{landing}::{n}", n, landing) for n in pytest_names(source, certain=False)]
    extension = landing.rpartition(".")[2]
    if runner is Runner.VITEST and extension in EXTENSIONS:
        return [Name(f"{landing} > {n}", n, landing, t) for n, t in declared_names_in(source)]
    if runner is Runner.PLAYWRIGHT and extension in EXTENSIONS:
        shown = [(n.replace(" > ", ARROW), t) for n, t in declared_names_in(source)]
        return [Name(f"{landing}{ARROW}{n}", n, landing, t) for n, t in shown]
    if runner is Runner.NODE_TEST and extension in EXTENSIONS:
        return [Name(n, n, landing) for n in node_names(source, nested=False, certain=False)]
    return []


def declared_names(definition: CheckDefinition, files: Mapping[str, Path]) -> Declared | None:
    """The names declared in the held-out files of a check whose runner is recognised, whether
    or not each was certain to run, or None when the runner is not recognised or the files
    declare none.

    `files` maps each landing path to the stored copy; nothing is read from the tree the check
    ran in."""
    runner = invocation(definition).runner
    lean = lean_arguments(definition) is not None
    if runner is Runner.UNKNOWN and not lean:
        return None
    names: dict[str, Name] = {}
    for landing in sorted(files)[:MAX_FILES]:
        source = _source(files[landing])
        if source is None:
            continue
        try:
            found = _in_file(runner, posixpath.normpath(landing), source, lean)
        except Exception:
            continue
        for name in found:
            if len(names) < MAX_NAMES:
                names.setdefault(name.qualified, name)
    if not names:
        return None
    return _declared(
        list(names.values()), SEPARATORS.get(runner, ""), FORBIDDEN_BEFORE.get(runner, "")
    )


class Pieces(NamedTuple):
    literals: tuple[str, ...]
    lead: bool
    trail: bool


def _pieces(text: str) -> Pieces | None:
    """The literal parts of a table's title, `%%` read as a percent sign, or None when it has no
    placeholder or no literal part."""
    parts = [""]
    at = 0
    holes = False
    for found in PLACEHOLDER.finditer(text):
        parts[-1] += text[at : found.start()]
        at = found.end()
        if found.group() == "%%":
            parts[-1] += "%"
        else:
            parts.append("")
            holes = True
    parts[-1] += text[at:]
    literals = tuple(part for part in parts if part)
    if not holes or not literals:
        return None
    return Pieces(literals, parts[0] == "", parts[-1] == "")


def _declared(names: list[Name], separator: str, forbidden: str) -> Declared:
    shown = list(dict.fromkeys(name.qualified for name in names))
    index = {text: at for at, text in enumerate(shown)}
    qualified: list[Entry] = []
    strong: list[Template] = []
    bare_strong: list[Template] = []
    weak: list[Template] = []
    owners: dict[str, list[Name]] = {}
    for name in names:
        whole = _pieces(name.qualified) if name.table else None
        title = _pieces(name.bare) if name.table else None
        if whole is None or title is None or len(strong) + len(weak) >= MAX_TEMPLATES:
            text = name.bare.replace("%%", "%") if name.table else name.bare
            owners.setdefault(text, []).append(name)
            qualified.extend((alias, index[name.qualified], ()) for alias in name.aliases)
            if name.qualified != name.bare:
                whole_text = name.qualified.replace("%%", "%") if name.table else name.qualified
                qualified.append((whole_text, index[name.qualified], ()))
            continue
        at = index[name.qualified]
        table_groups: tuple[str, ...] = (name.group,)
        chars = len("".join("".join(title.literals).split()))
        if chars < MIN_TEMPLATE_CHARS:
            weak.append((whole.literals, at, whole.lead, whole.trail, table_groups))
            continue
        strong.append((whole.literals, at, whole.lead, whole.trail, table_groups))
        if not title.lead:
            bare_strong.append((title.literals, at, False, title.trail, table_groups))
    bare: list[Entry] = []
    for text, group in owners.items():
        groups = tuple(dict.fromkeys(name.group for name in group))
        if len(group) == 1:
            bare.append((text, index[group[0].qualified], groups))
            continue
        if text not in index:
            index[text] = len(shown)
            shown.append(text)
        bare.append((text, index[text], groups))
    tiers = [
        Tier("", tuple(qualified), tuple(strong)),
        Tier(separator, tuple(bare), tuple(bare_strong), forbidden),
        Tier("", (), tuple(weak)),
    ]
    return Declared(tuple(shown), tuple(tier for tier in tiers if tier[1] or tier[2]))

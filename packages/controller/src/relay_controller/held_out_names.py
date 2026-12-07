"""The test names a held-out check's own files declare, read from their stored copies."""

import posixpath
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from relay_controller.expected_files import MAX_FILE_BYTES, MAX_FILES
from relay_controller.expected_go import names_in as go_names
from relay_controller.expected_node import EXTENSIONS
from relay_controller.expected_node import names_in as node_names
from relay_controller.expected_pytest import names_in as pytest_names
from relay_controller.expected_rust import names_in as rust_names
from relay_controller.runners import Runner, invocation
from relay_domain.acceptance import CheckDefinition

MAX_NAMES = 10_000
MAX_SHOWN_CHARS = 200
MAX_TEMPLATES = 200
PLACEHOLDER = re.compile(r"%[sdifjoOp#]|\$[A-Za-z_][\w.]*|\$\d+")
JS_RUNNERS = (Runner.VITEST, Runner.NODE_TEST)
SEPARATORS = {Runner.PYTEST: "::", Runner.VITEST: " > "}

Literal = tuple[str, int, tuple[str, ...]]
Entry = Literal
Template = tuple[tuple[str, ...], int, bool, bool]


class Tier(NamedTuple):
    """Texts a log line is searched for. A name that follows `separator` after a path must be in
    one of the `groups` of its entry. A template is literal parts with anything between them."""

    separator: str
    literals: tuple[Literal, ...]
    templates: tuple[Template, ...]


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


def _source(path: Path) -> str | None:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        return None if len(data) > MAX_FILE_BYTES else data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _in_file(runner: Runner, landing: str, source: str) -> list[Name]:
    """The names `source` declares, each with its qualified and its bare text; the same text
    when a name has no qualified form."""
    if runner is Runner.GO and landing.endswith("_test.go"):
        return [Name(n, n, landing) for n in go_names(source, certain=False)]
    if runner is Runner.CARGO and landing.endswith(".rs"):
        return [Name(n, n, landing) for n in rust_names(source, certain=False)]
    if runner is Runner.PYTEST and landing.endswith(".py"):
        return [Name(f"{landing}::{n}", n, landing) for n in pytest_names(source, certain=False)]
    extension = landing.rpartition(".")[2]
    if runner is Runner.VITEST and extension in EXTENSIONS:
        return [Name(f"{landing} > {n}", n, landing) for n in node_names(source, certain=False)]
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
    if runner is Runner.UNKNOWN:
        return None
    names: dict[str, Name] = {}
    for landing in sorted(files)[:MAX_FILES]:
        source = _source(files[landing])
        if source is None:
            continue
        try:
            found = _in_file(runner, posixpath.normpath(landing), source)
        except Exception:
            continue
        for name in found:
            if len(names) < MAX_NAMES:
                names.setdefault(name.qualified, name)
    if not names:
        return None
    return _declared(list(names.values()), SEPARATORS.get(runner, ""), runner in JS_RUNNERS)


def _template(text: str, index: int) -> Template | None:
    found = list(PLACEHOLDER.finditer(text))
    literals = tuple(part.replace("%%", "%") for part in PLACEHOLDER.split(text) if part)
    if not found or not literals:
        return None
    return literals, index, found[0].start() == 0, found[-1].end() == len(text)


def _tier(separator: str, entries: Sequence[Entry], templated: bool) -> Tier:
    literals: list[Literal] = []
    templates: list[Template] = []
    for text, index, groups in entries:
        template = _template(text, index) if templated and len(templates) < MAX_TEMPLATES else None
        if template is not None:
            templates.append(template)
        else:
            literals.append((text, index, groups))
    return Tier(separator, tuple(literals), tuple(templates))


def _declared(names: list[Name], separator: str, templated: bool) -> Declared:
    shown = list(dict.fromkeys(name.qualified for name in names))
    index = {text: at for at, text in enumerate(shown)}
    owners: dict[str, list[Name]] = {}
    for name in names:
        owners.setdefault(name.bare, []).append(name)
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
    qualified = [(n.qualified, index[n.qualified], ()) for n in names if n.qualified != n.bare]
    tiers = [
        _tier("", qualified, templated),
        _tier(separator, bare, templated),
    ]
    return Declared(
        tuple(text[:MAX_SHOWN_CHARS] for text in shown), tuple(t for t in tiers if t[1] or t[2])
    )

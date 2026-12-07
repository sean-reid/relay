"""The test names a held-out check's own files declare, read from their stored copies."""

import posixpath
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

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

Tier = tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class Declared:
    """What the worker may be told is failing: `shown` lines the controller wrote, and `tiers` of
    (text, index into shown) a log line is searched for, the first tier that has a hit deciding."""

    shown: tuple[str, ...]
    tiers: tuple[Tier, ...]


def _source(path: Path) -> str | None:
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        return None if len(data) > MAX_FILE_BYTES else data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _in_file(runner: Runner, landing: str, source: str) -> list[tuple[str, str]]:
    """(qualified, bare) for each name `source` declares; the same text when a name has no
    qualified form."""
    if runner is Runner.GO and landing.endswith("_test.go"):
        return [(name, name) for name in go_names(source, certain=False)]
    if runner is Runner.CARGO and landing.endswith(".rs"):
        return [(name, name) for name in rust_names(source, certain=False)]
    if runner is Runner.PYTEST and landing.endswith(".py"):
        return [(f"{landing}::{name}", name) for name in pytest_names(source, certain=False)]
    extension = landing.rpartition(".")[2]
    if runner is Runner.VITEST and extension in EXTENSIONS:
        return [(f"{landing} > {name}", name) for name in node_names(source, certain=False)]
    if runner is Runner.NODE_TEST and extension in EXTENSIONS:
        return [(name, name) for name in node_names(source, nested=False, certain=False)]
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
    pairs: dict[str, str] = {}
    for landing in sorted(files)[:MAX_FILES]:
        source = _source(files[landing])
        if source is None:
            continue
        try:
            found = _in_file(runner, posixpath.normpath(landing), source)
        except Exception:
            continue
        for qualified, bare in found:
            if len(pairs) < MAX_NAMES:
                pairs.setdefault(qualified, bare)
    if not pairs:
        return None
    return _declared(pairs)


def _declared(pairs: Mapping[str, str]) -> Declared:
    shown = list(dict.fromkeys(pairs))
    index = {text: at for at, text in enumerate(shown)}
    by_bare: dict[str, list[str]] = {}
    for qualified, bare in pairs.items():
        by_bare.setdefault(bare, []).append(qualified)
    bare_tier: list[tuple[str, int]] = []
    for bare, owners in by_bare.items():
        if len(owners) == 1:
            bare_tier.append((bare, index[owners[0]]))
            continue
        if bare not in index:
            index[bare] = len(shown)
            shown.append(bare)
        bare_tier.append((bare, index[bare]))
    qualified_tier = tuple((q, index[q]) for q, b in pairs.items() if q != b)
    tiers = tuple(tier for tier in (qualified_tier, tuple(bare_tier)) if tier)
    return Declared(tuple(text[:MAX_SHOWN_CHARS] for text in shown), tiers)

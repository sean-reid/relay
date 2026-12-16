"""Which tests of a changed test file the change added or edited, by comparing the file at the
merge base with the file at head."""

import ast
import re
from dataclasses import dataclass

from relay_domain.testfiles import Language, go_test_functions

LINES = re.compile(r"\r\n|\r|\n")
UNREADABLE = (SyntaxError, ValueError, RecursionError, MemoryError)
Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class Selection:
    """The names of the tests whose source differs from the base, and how many the file holds.
    `decorated_only` are the changed ones whose only change is above the `def`, as a new case in a
    parametrize list is; `shell_changed` says code that is not a test changed: a constant, a
    fixture, a helper or an import."""

    changed: frozenset[str]
    total: int
    decorated_only: frozenset[str] = frozenset()
    shell_changed: bool = False


@dataclass(frozen=True)
class PythonTests:
    tests: dict[str, tuple[str, str]]
    shell: str


def _start(node: Function | ast.ClassDef) -> int:
    return min([node.lineno, *(item.lineno for item in node.decorator_list)])


def _plain_class(node: ast.ClassDef) -> bool:
    """A class pytest collects by its name alone: no base class, so no inherited or unittest
    tests, and no class inside it."""
    return (
        not node.bases
        and not node.keywords
        and not any(isinstance(item, ast.ClassDef) for item in node.body)
    )


def python_tests(source: str) -> PythonTests | None:
    """The source of each test function and each method of a `Test` class, as the decorated text
    and the text from the `def`, by the name pytest shows, and the text of everything else at the
    top of the module. None when the file does not parse or holds a class this cannot read: one
    with a base class, which may inherit tests, or a class inside a test class."""
    try:
        tree = ast.parse(source)
    except UNREADABLE:
        return None
    lines = LINES.split(source)

    def text(first: int, last: int | None) -> str:
        return "\n".join(lines[first - 1 : last])

    tests: dict[str, tuple[str, str]] = {}
    shell: list[str] = []
    for node in tree.body:
        if isinstance(node, Function) and node.name.startswith("test"):
            tests[node.name] = (
                text(_start(node), node.end_lineno),
                text(node.lineno, node.end_lineno),
            )
        elif isinstance(node, ast.ClassDef) and (node.bases or node.keywords):
            return None
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            if not _plain_class(node):
                return None
            header = text(_start(node), node.lineno)
            for item in node.body:
                if isinstance(item, Function) and item.name.startswith("test"):
                    whole = text(_start(item), item.end_lineno)
                    tests[f"{node.name}::{item.name}"] = (
                        f"{header}\n{whole}",
                        text(item.lineno, item.end_lineno),
                    )
                else:
                    shell.append(text(item.lineno, item.end_lineno))
        else:
            first = _start(node) if isinstance(node, Function | ast.ClassDef) else node.lineno
            shell.append(text(first, node.end_lineno))
    return PythonTests(tests, "\n".join(shell))


def select(language: Language, before: str | None, after: str) -> Selection | None:
    """The tests `after` adds or edits against `before`, or None where the language's tests
    cannot be told apart in a file or the file cannot be read."""
    if language is Language.PYTHON:
        now = python_tests(after)
        if now is None:
            return None
        then = python_tests(before) if before is not None else None
        old = then.tests if then else {}
        changed = frozenset(
            name for name, (text, _) in now.tests.items() if name not in old or old[name][0] != text
        )
        decorated = frozenset(
            name for name in changed if name in old and old[name][1] == now.tests[name][1]
        )
        return Selection(
            changed, len(now.tests), decorated, then is not None and then.shell != now.shell
        )
    if language is Language.GO:
        found = go_test_functions(after)
        existing = go_test_functions(before) if before is not None else {}
        return Selection(
            frozenset(name for name, text in found.items() if existing.get(name) != text),
            len(found),
        )
    return None

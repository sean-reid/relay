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
class PythonTest:
    """A test's text with its decorators and class header, its text from the `def`, the header, and
    its decorators."""

    text: str
    body: str
    header: str
    decorators: tuple[ast.expr, ...]


@dataclass(frozen=True)
class PythonTests:
    tests: dict[str, PythonTest]
    shell: str


def _elements(call: ast.Call) -> tuple[list[ast.expr], list[ast.expr], list[ast.keyword]] | None:
    """The arguments before the values of a parametrize call, its list of values, and the rest."""
    values = None
    others = list(call.keywords)
    for keyword in call.keywords:
        if keyword.arg == "argvalues":
            values = keyword.value
            others = [item for item in others if item is not keyword]
    before = list(call.args[:1])
    if values is None and len(call.args) >= 2:
        values = call.args[1]
        before = list(call.args[:1]) + list(call.args[2:])
    if not isinstance(values, ast.List | ast.Tuple):
        return None
    return before, list(values.elts), others


def _dumps(nodes: list[ast.expr] | list[ast.keyword]) -> list[str]:
    return [ast.dump(node) for node in nodes]


def _grown(old: ast.expr, new: ast.expr) -> bool:
    """Whether `new` is `old` with only elements added to a parametrize list."""
    if ast.dump(old) == ast.dump(new):
        return True
    if not (isinstance(old, ast.Call) and isinstance(new, ast.Call)):
        return False
    if ast.dump(old.func) != ast.dump(new.func) or not ast.dump(old.func).endswith(
        "'parametrize', ctx=Load())"
    ):
        return False
    first, second = _elements(old), _elements(new)
    if first is None or second is None:
        return False
    if _dumps(first[0]) != _dumps(second[0]) or _dumps(first[2]) != _dumps(second[2]):
        return False
    remaining = iter(_dumps(second[1]))
    return all(item in remaining for item in _dumps(first[1]))


def additive(old: PythonTest, new: PythonTest) -> bool:
    """Whether the only change to a test is elements added to a parametrize list, so every id it
    had is the same test as before."""
    return (
        old.header == new.header
        and old.body == new.body
        and len(old.decorators) == len(new.decorators)
        and all(_grown(a, b) for a, b in zip(old.decorators, new.decorators, strict=True))
    )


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

    tests: dict[str, PythonTest] = {}
    shell: list[str] = []
    for node in tree.body:
        if isinstance(node, Function) and node.name.startswith("test"):
            tests[node.name] = PythonTest(
                text(_start(node), node.end_lineno),
                text(node.lineno, node.end_lineno),
                "",
                tuple(node.decorator_list),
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
                    tests[f"{node.name}::{item.name}"] = PythonTest(
                        f"{header}\n{whole}",
                        text(item.lineno, item.end_lineno),
                        header,
                        tuple(item.decorator_list),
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
            name
            for name, test in now.tests.items()
            if name not in old or old[name].text != test.text
        )
        decorated = frozenset(
            name for name in changed if name in old and additive(old[name], now.tests[name])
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

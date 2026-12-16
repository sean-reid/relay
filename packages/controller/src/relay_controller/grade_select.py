"""Which tests of a changed test file the change added or edited, by comparing the file at the
merge base with the file at head."""

import ast
from dataclasses import dataclass

from relay_domain.testfiles import Language, go_test_functions


@dataclass(frozen=True)
class Selection:
    """The names of the tests whose source differs from the base, and how many the file holds."""

    changed: frozenset[str]
    total: int


def _segment(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    return min([node.lineno, *(item.lineno for item in node.decorator_list)])


def python_tests(source: str) -> dict[str, str] | None:
    """The source, decorators included, of each test function and each method of a `Test` class,
    by the name pytest shows; None when the file does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    lines = source.splitlines()
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            found[node.name] = "\n".join(lines[_segment(node) - 1 : node.end_lineno])
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            header = "\n".join(lines[_segment(node) - 1 : node.lineno])
            for item in node.body:
                if isinstance(
                    item, ast.FunctionDef | ast.AsyncFunctionDef
                ) and item.name.startswith("test"):
                    body = "\n".join(lines[_segment(item) - 1 : item.end_lineno])
                    found[f"{node.name}::{item.name}"] = f"{header}\n{body}"
    return found


def select(language: Language, before: str | None, after: str) -> Selection | None:
    """The tests `after` adds or edits against `before`, or None where the language's tests
    cannot be told apart in a file."""
    if language is Language.PYTHON:
        now = python_tests(after)
        then = python_tests(before) if before is not None else {}
        if now is None:
            return None
        then = then if then is not None else {}
    elif language is Language.GO:
        now = go_test_functions(after)
        then = go_test_functions(before) if before is not None else {}
    else:
        return None
    return Selection(
        frozenset(name for name, text in now.items() if then.get(name) != text), len(now)
    )

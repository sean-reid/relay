"""A pytest plugin that writes which endpoint fixtures each collected test reaches.

A test reaches a fixture when the fixture is in its closure, or when a fixture or the test
itself asks for it with request.getfixturevalue("name"), followed until nothing new appears.
"""

import ast
import inspect
import json
import os
import textwrap
from collections.abc import Callable
from typing import Any

ENDPOINTS = ("dynamodb_endpoint", "s3_endpoint")

Scan = tuple[set[str], list[str]]
_scans: dict[int, Scan] = {}


def _asks(func: Callable[..., Any], params: list[Any], values: dict[str, Any]) -> Scan:
    """Fixture names that func requests by name, and the places it requests one it cannot name."""
    found: set[str] = set()
    untraced: list[str] = []
    try:
        lines, first = inspect.getsourcelines(func)
        path = inspect.getsourcefile(func) or "?"
    except (OSError, TypeError):
        return found, untraced
    for node in ast.walk(ast.parse(textwrap.dedent("".join(lines)))):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        callee = node.func
        called = callee.attr if isinstance(callee, ast.Attribute) else getattr(callee, "id", "")
        if called != "getfixturevalue":
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            found.add(arg.value)
        elif isinstance(arg, ast.Attribute) and arg.attr == "param" and params:
            found.update(str(param) for param in params if isinstance(param, str))
        elif isinstance(arg, ast.Name) and isinstance(values.get(arg.id), str):
            found.add(values[arg.id])
        else:
            untraced.append(f"{path}:{first + arg.lineno - 1}")
    return found, untraced


def _scan(func: Callable[..., Any], params: list[Any], values: dict[str, Any]) -> Scan:
    if params or values:
        return _asks(func, params, values)
    if id(func) not in _scans:
        _scans[id(func)] = _asks(func, params, values)
    return _scans[id(func)]


def _reached(item: Any, untraced: set[str]) -> set[str]:
    manager = item.session._fixturemanager
    values = dict(getattr(getattr(item, "callspec", None), "params", {}))
    seen: set[str] = set()
    pending = list(item.fixturenames)
    function = getattr(item, "function", None)
    if function is not None:
        names, missed = _scan(function, [], values)
        pending.extend(names)
        untraced.update(missed)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        for definition in manager.getfixturedefs(name, item) or ():
            pending.extend(definition.argnames)
            names, missed = _scan(definition.func, list(definition.params or ()), {})
            pending.extend(names)
            untraced.update(missed)
    return seen


_skipped: list[str] = []


def pytest_collectreport(report: Any) -> None:
    if report.skipped:
        _skipped.append(report.nodeid)


def pytest_collection_modifyitems(items: list[Any]) -> None:
    untraced: set[str] = set()
    rows = []
    for item in items:
        reached = _reached(item, untraced)
        rows.append(
            {
                "file": item.path.relative_to(item.config.rootpath).as_posix(),
                "nodeid": item.nodeid,
                "needs": sorted(reached.intersection(ENDPOINTS)),
                "marks": sorted({mark.name for mark in item.iter_markers()}),
            }
        )
    with open(os.environ["FIXTURE_REPORT"], "w", encoding="utf-8") as out:
        json.dump({"rows": rows, "untraced": sorted(untraced), "skipped": sorted(_skipped)}, out)

"""The tests pytest collects by its default names, read with `ast` from trusted files."""

import ast
import posixpath
from collections.abc import Iterator, Sequence

from relay_controller.expected_files import ExpectedTest, Reader, Trust

CONFIG_FILES = ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")
CONFIG_KEYS = (
    "python_files",
    "python_classes",
    "python_functions",
    "norecursedirs",
    "addopts",
    "confcutdir",
    "consider_namespace_packages",
)
HOOKS = (
    "pytest_collection_modifyitems",
    "pytest_ignore_collect",
    "pytest_collect_file",
    "pytest_pycollect_makeitem",
    "pytest_generate_tests",
    "pytest_collection",
)
SKIPPED_DIRECTORIES = frozenset(
    ["build", "dist", "node_modules", "venv", "CVS", "_darcs", "{arch}", "__pycache__"]
)
SELECTING_SHORT = frozenset("kmcpoWh")
SELECTING_LONG = (
    "--deselect",
    "--ignore",
    "--lf",
    "--last-failed",
    "--ff",
    "--failed-first",
    "--nf",
    "--new-first",
    "--sw",
    "--stepwise",
    "--co",
    "--collect",
    "--pyargs",
    "--confcutdir",
    "--rootdir",
    "--override",
    "--doctest",
    "--setup-plan",
    "--fixtures",
    "--markers",
    "--version",
    "--help",
    "--trace-config",
    "--keep-duplicates",
)
HARMLESS_MARKS = frozenset({"usefixtures", "filterwarnings"})
SKIPPING_MARKS = frozenset({"skip", "skipif", "xfail"})
SKIPPING_CALLS = frozenset({"skip", "importorskip"})

Selection = tuple[str, tuple[str, ...]]


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _marks(value: ast.expr) -> list[str] | None:
    """The mark names in a `pytestmark` value, or None when it is anything but marks."""
    items = value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
    names: list[str] = []
    for item in items:
        target = item.func if isinstance(item, ast.Call) else item
        dotted = _dotted(target)
        if not dotted.startswith("pytest.mark."):
            return None
        names.append(dotted.removeprefix("pytest.mark."))
    return names


def _parametrized(call: ast.Call) -> bool:
    """Whether a `parametrize` mark lists at least one plain value, none of them `pytest.param`."""
    values = call.args[1] if len(call.args) > 1 else None
    for keyword in call.keywords:
        if keyword.arg == "argvalues":
            values = keyword.value
    if not isinstance(values, ast.List | ast.Tuple) or not values.elts:
        return False
    return not any(isinstance(item, ast.Call) for item in values.elts)


def _decorated_plainly(item: ast.FunctionDef | ast.ClassDef, method: bool) -> bool:
    for decorator in item.decorator_list:
        call = decorator if isinstance(decorator, ast.Call) else None
        dotted = _dotted(call.func if call else decorator)
        if method and dotted in ("staticmethod", "classmethod") and call is None:
            continue
        if dotted == "pytest.mark.parametrize" and call is not None and _parametrized(call):
            continue
        if dotted.removeprefix("pytest.mark.") in HARMLESS_MARKS and dotted.startswith(
            "pytest.mark."
        ):
            continue
        return False
    return True


def _statements(body: Sequence[ast.stmt]) -> Iterator[ast.AST]:
    """Every node of a module's own code, not looking inside a function, class or lambda."""
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))


def _module_left_out(tree: ast.Module) -> bool:
    for node in _statements(tree.body):
        if isinstance(node, ast.Call):
            called = _dotted(node.func)
            if called.rpartition(".")[2] in SKIPPING_CALLS:
                return True
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [target.id for target in targets if isinstance(target, ast.Name)]
            if "__test__" in names or any(
                isinstance(target, ast.Attribute) and target.attr == "__test__"
                for target in targets
            ):
                return True
            if "pytestmark" in names and node.value is not None:
                marks = _marks(node.value)
                if marks is None or any(mark not in HARMLESS_MARKS for mark in marks):
                    return True
    return False


def _yields(function: ast.FunctionDef) -> bool:
    return any(isinstance(node, ast.Yield | ast.YieldFrom) for node in ast.walk(function))


def _assigned(body: Sequence[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for item in body:
        if isinstance(item, ast.Assign):
            targets = item.targets
        elif isinstance(item, ast.AnnAssign):
            targets = [item.target]
        else:
            continue
        names |= {target.id for target in targets if isinstance(target, ast.Name)}
    return names


def _in_class(body: Sequence[ast.stmt], prefix: str) -> list[str]:
    defined = {item.name for item in body if isinstance(item, ast.FunctionDef)}
    if defined & {"__init__", "__new__"} or _assigned(body) & {"pytestmark", "__test__"}:
        return []
    found: list[str] = []
    for item in body:
        if isinstance(item, ast.FunctionDef) and item.name.startswith("test"):
            if _decorated_plainly(item, method=True) and not _yields(item):
                found.append(f"{prefix}::{item.name}")
        elif isinstance(item, ast.ClassDef) and item.name.startswith("Test"):
            found += _class_tests(item, f"{prefix}::{item.name}")
    return found


def _class_tests(item: ast.ClassDef, name: str) -> list[str]:
    plain = not item.keywords and all(
        isinstance(base, ast.Name) and base.id == "object" for base in item.bases
    )
    if not plain or not _decorated_plainly(item, method=False):
        return []
    return _in_class(item.body, name)


def names_in(source: str) -> list[str]:
    """The tests of one module under pytest's default names: functions `test*` and methods
    `test*` of classes `Test*` that derive from nothing and have no `__init__`.

    Left out: skip, skipif and xfail marks, any other decorator, a parameter set that may be
    empty, generators, async functions, and the whole module when it has a `pytestmark` other
    than harmless marks, calls `pytest.skip` or `importorskip`, or sets `__test__`."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    if _module_left_out(tree):
        return []
    found: list[str] = []
    for item in tree.body:
        if isinstance(item, ast.FunctionDef) and item.name.startswith("test"):
            if _decorated_plainly(item, method=False) and not _yields(item):
                found.append(item.name)
        elif isinstance(item, ast.ClassDef) and item.name.startswith("Test"):
            found += _class_tests(item, item.name)
    return list(dict.fromkeys(found))


def _configured(reader: Reader, files: Sequence[str], with_testpaths: bool) -> bool:
    """Whether a config file or a conftest changes what pytest collects."""
    keys = (*CONFIG_KEYS, "testpaths") if with_testpaths else CONFIG_KEYS
    for name in CONFIG_FILES:
        text = reader.read(name)
        if text is not None and any(key in text for key in keys):
            return True
    for path in files:
        if posixpath.basename(path) == "conftest.py":
            text = reader.read(path)
            if text is not None and any(hook in text for hook in HOOKS):
                return True
    return False


def _without_disabled_plugins(args: Sequence[str]) -> list[str]:
    """`args` without `-p no:name`, which only turns a plugin off."""
    kept: list[str] = []
    at = 0
    while at < len(args):
        if args[at] == "-p" and args[at + 1 : at + 2] and args[at + 1].startswith("no:"):
            at += 2
        elif args[at].startswith("-pno:"):
            at += 1
        else:
            kept.append(args[at])
            at += 1
    return kept


def _selection(args: Sequence[str], reader: Reader) -> list[Selection] | None:
    """The (path, node id parts) pairs the arguments name, or None when they select tests any
    other way."""
    chosen: list[Selection] = []
    positional = False
    for word in _without_disabled_plugins(args):
        if word == "--":
            positional = True
        elif not positional and word.startswith("--"):
            if word.startswith(SELECTING_LONG):
                return None
        elif not positional and word.startswith("-") and word != "-":
            for letter in word[1:]:
                if letter == "r":
                    break
                if letter in SELECTING_SHORT:
                    return None
        else:
            path, *tail = word.split("::")
            clean = posixpath.normpath(path)
            if clean.startswith(("/", "..")) or not (
                reader.exists(clean) or reader.children(clean)
            ):
                return None
            chosen.append((clean, tuple(tail)))
    return chosen


def _skipped(name: str) -> bool:
    return name in SKIPPED_DIRECTORIES or name.startswith(".") or name.endswith(".egg")


def _default_name(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _chosen(path: str, selected: Sequence[Selection]) -> tuple[str, ...] | None:
    """The node id parts of the argument that selects `path`, or None when none does. A file
    named in full is collected under any name."""
    for target, tail in selected:
        if path == target:
            return tail
        if (target == "." or path.startswith(f"{target}/")) and _default_name(
            posixpath.basename(path)
        ):
            return tail
    return None


def pytest_tests(
    reader: Reader, trust: Trust, args: Sequence[str]
) -> tuple[ExpectedTest, ...] | None:
    """The tests of the trusted test files the arguments select, or None when they select by
    name, mark or plugin, or a config file or conftest changes what pytest collects."""
    selected = _selection(args, reader)
    if selected is None:
        return None
    files = reader.walk(_skipped)
    if _configured(reader, files, with_testpaths=not selected):
        return None
    found: list[ExpectedTest] = []
    for path in files:
        if not path.endswith(".py") or not trust(path):
            continue
        chosen = _chosen(path, selected or [(".", ())])
        if chosen is None:
            continue
        tail = [part.partition("[")[0] for part in chosen]
        for name in names_in(reader.read(path) or ""):
            if _under(name, tail):
                found.append(ExpectedTest(path, name))
    return tuple(sorted(set(found)))


def _under(name: str, tail: Sequence[str]) -> bool:
    wanted = "::".join(tail)
    return not wanted or name == wanted or name.startswith(f"{wanted}::")

"""Which paths are test files, and which are the support files that sit beside them."""

import re
from enum import StrEnum

from relay_domain.environments import GO, NODE, RUST, SHELL

TEST_DIRECTORIES = (
    "test",
    "tests",
    "__tests__",
    "__snapshots__",
    "__fixtures__",
    "fixtures",
    "testdata",
)
SCRIPT = r"[cm]?[jt]s"
SCRIPT_TEST_FORMS = (
    (re.compile(rf"[^/]+\.((?:test|spec)(?:-d)?\.(?:{SCRIPT}|[jt]sx))"), "*.{0}"),
    (re.compile(rf"[^/]+(-test\.{SCRIPT})"), "*{0}"),
    (re.compile(rf"[^/]+(_test\.{SCRIPT})"), "*{0}"),
    (re.compile(rf"(test-)[^/]+(\.{SCRIPT})"), "{0}*{1}"),
    (re.compile(rf"(test\.{SCRIPT})"), "{0}"),
)
SNAPSHOT_FORM = (re.compile(r"[^/]+(\.snap(?:shot)?)"), "*{0}")
TEST_FILE_FORMS = (*SCRIPT_TEST_FORMS, SNAPSHOT_FORM)
INLINE_RUST_TESTS = re.compile(r"#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]")
GO_TEST_FUNCTION = re.compile(
    r"^func\s+((?:Test|Fuzz)(?:[^a-z\s(]\w*)?)\s*\(.*?(?:^\}|\Z)", re.MULTILINE | re.DOTALL
)
CONFIG_FILES = re.compile(
    r"(?:uv\.lock|poetry\.lock|Pipfile(?:\.lock)?|requirements[^/]*\.txt|pyproject\.toml|setup\.(?:py|cfg)"
    r"|tox\.ini|pytest\.ini|conftest\.py|go\.(?:mod|sum|work)|Cargo\.(?:toml|lock)|build\.rs"
    r"|package(?:-lock)?\.json|npm-shrinkwrap\.json|(?:vitest|vite|jest)\.config\..*|tsconfig.*\.json)"
)
GO_SUPPORT_DIRECTORIES = ("testdata",)
VENDORED = ("vendor", "node_modules")


class Language(StrEnum):
    PYTHON = "python"
    GO = "go"
    RUST = "rust"
    NODE = "node"


ENVIRONMENTS = {
    Language.PYTHON: SHELL,
    Language.GO: GO,
    Language.RUST: RUST,
    Language.NODE: NODE,
}


class Role(StrEnum):
    TEST = "test"
    SUPPORT = "support"


def _parts(path: str) -> list[str]:
    return path.split("/")


def is_python_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def is_go_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith("_test.go") and name[0] not in "._"


def is_rust_test(path: str) -> bool:
    """A file cargo builds as its own test target: a `.rs` file directly in a `tests` directory."""
    parts = _parts(path)
    return len(parts) >= 2 and parts[-2] == "tests" and parts[-1].endswith(".rs")


def is_node_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(form.fullmatch(name) for form, _ in SCRIPT_TEST_FORMS)


def has_inline_rust_tests(path: str, source: str) -> bool:
    """Whether a Rust source file that is not a test target holds a `#[cfg(test)]` module."""
    return (
        path.endswith(".rs")
        and not is_rust_test(path)
        and INLINE_RUST_TESTS.search(source) is not None
    )


def _under(path: str, directories: tuple[str, ...]) -> bool:
    return any(part in directories for part in _parts(path)[:-1])


def role(path: str, language: Language) -> Role | None:
    """TEST for a file the language's runner takes as a test, SUPPORT for one only tests read: a
    conftest, a fixture or a test data file, and None for anything else, which is source."""
    if any(part in VENDORED for part in _parts(path)):
        return None
    match language:
        case Language.PYTHON:
            if is_python_test(path):
                return Role.TEST
            name = path.rsplit("/", 1)[-1]
            if name == "conftest.py" or _under(path, TEST_DIRECTORIES):
                return Role.SUPPORT
        case Language.GO:
            if is_go_test(path):
                return Role.TEST
            if _under(path, GO_SUPPORT_DIRECTORIES):
                return Role.SUPPORT
        case Language.RUST:
            if is_rust_test(path):
                return Role.TEST
            if "tests" in _parts(path)[:-1]:
                return Role.SUPPORT
        case Language.NODE:
            if is_node_test(path):
                return Role.TEST
            name = path.rsplit("/", 1)[-1]
            if SNAPSHOT_FORM[0].fullmatch(name) or _under(path, TEST_DIRECTORIES):
                return Role.SUPPORT
    return None


def languages_of(paths: list[str]) -> set[Language]:
    """The languages whose test files are among `paths`."""
    return {
        language for language in Language for path in paths if role(path, language) is Role.TEST
    }


def go_test_functions(source: str) -> dict[str, str]:
    """The text of each top-level `Test` and `Fuzz` function of a `_test.go` file, by name.
    `TestMain` and a name with a lowercase letter right after the prefix are not tests."""
    return {
        match[1]: match[0] for match in GO_TEST_FUNCTION.finditer(source) if match[1] != "TestMain"
    }


def config_changes(paths: list[str]) -> list[str]:
    """The paths that are a lock file, a manifest or a test configuration."""
    return [path for path in paths if CONFIG_FILES.fullmatch(path.rsplit("/", 1)[-1])]

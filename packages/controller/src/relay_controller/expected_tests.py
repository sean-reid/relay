"""The tests a check is expected to run, listed from files its task cannot change."""

from collections.abc import Collection
from pathlib import Path

from relay_controller.expected_files import ExpectedTest, Reader, Trust
from relay_controller.expected_go import go_tests
from relay_controller.expected_node import node_test_tests, vitest_tests
from relay_controller.expected_playwright import playwright_tests
from relay_controller.expected_pytest import pytest_tests
from relay_controller.expected_rust import rust_tests
from relay_controller.runners import Runner, invocation
from relay_domain.acceptance import CheckDefinition

__all__ = ["ExpectedTest", "expected_tests"]


def expected_tests(
    definition: CheckDefinition,
    tree: Path,
    landed: Collection[str] = (),
    reader: Reader | None = None,
) -> tuple[ExpectedTest, ...] | None:
    """The names the check should run, read by static parse from `tree`, the check's own copy,
    before anything runs in it. `landed` is the paths its held-out overlay put there, and `reader`
    stands in for a reader of `tree` when the overlay is not laid over it.

    Only files the protected paths cover, or the overlay landed, are read for names. None means
    the runner is not recognised or its arguments select tests in a way the lister does not
    follow, so no list is made; an empty tuple means the arguments select no listed file. A
    file that is too big, not UTF-8 or not parseable gives no names, and so does any other
    failure of a lister, since the list is advice."""
    call = invocation(definition)
    if call.runner is Runner.UNKNOWN:
        return None
    try:
        reader = reader or Reader(tree)
        trust = Trust(definition.protected_paths, landed)
        match call.runner:
            case Runner.GO:
                return go_tests(reader, trust, call.args)
            case Runner.CARGO:
                return rust_tests(reader, trust, call.args)
            case Runner.PYTEST:
                return pytest_tests(reader, trust, call.args)
            case Runner.VITEST:
                return vitest_tests(reader, trust, call.args)
            case Runner.PLAYWRIGHT:
                return playwright_tests(reader, trust, call.args)
            case Runner.NODE_TEST:
                return node_test_tests(reader, trust, call.args)
    except Exception:
        return None
    return None

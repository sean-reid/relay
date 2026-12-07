"""The list of expected tests against the names real runs print in the real images, for the toy
handoffs and for a pytest project. A lister that returns nothing fails each of these."""

import json
import re
import shlex
import shutil
from pathlib import Path

import pytest
from box_support import copy_of, sandbox_for
from box_support import run as run
from go_support import GO
from go_support import HELD_OUT as GO_HELD
from go_support import TOY as GO_TOY
from node_support import HELD_OUT as NODE_HELD
from node_support import NODE
from node_support import TOY as NODE_TOY
from prove_support import HANDOFFS
from rust_support import HELD_OUT as RUST_HELD
from rust_support import RUST
from rust_support import TOY as RUST_TOY

from relay_controller.container import DockerSandbox
from relay_controller.expected_tests import ExpectedTest, expected_tests
from relay_controller.ran_tests import unseen
from relay_controller.runners import recognise
from relay_domain.acceptance import CheckDefinition
from relay_domain.environments import SHELL

pytestmark = pytest.mark.docker

VITEST_MARKS = "".join(chr(code) for code in (0x2713, 0x2714, 0xD7))
SPEC_MARKS = "".join(chr(code) for code in (0x2714, 0x2716))


def definitions(fixture: str) -> list[CheckDefinition]:
    path = HANDOFFS / fixture / "acceptance.json"
    return [CheckDefinition.model_validate(item) for item in json.loads(path.read_text())["checks"]]


def landed_tree(tmp_path: Path, tree: Path, held_out: Path | None) -> tuple[Path, list[str]]:
    """A copy of `tree` with the held-out files laid over it, and the paths they landed at."""
    copy = copy_of(tree, tmp_path)
    landed: list[str] = []
    if held_out is not None:
        for source in sorted(held_out.rglob("*")):
            if source.is_file():
                relative = source.relative_to(held_out)
                (copy / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, copy / relative)
                landed.append(relative.as_posix())
    return copy, landed


def listing(check: CheckDefinition, tree: Path, landed: list[str]) -> tuple[ExpectedTest, ...]:
    found = expected_tests(check, tree, landed)
    assert found, f"{check.id} listed no tests: {found!r}"
    return found


def printed(log: str, pattern: str) -> set[str]:
    return set(re.findall(pattern, log, re.MULTILINE))


def by_group(found: tuple[ExpectedTest, ...], group: str) -> set[str]:
    return {item.name for item in found if item.group == group}


def ran(box: DockerSandbox, tree: Path, argv: list[str], tmp_path: Path) -> str:
    status, log = run(box, tree, shlex.join(argv), tmp_path / "run", seconds=900)
    assert status == 0, log
    return log


@pytest.fixture(scope="module")
def go_box() -> DockerSandbox:
    return sandbox_for(GO)


@pytest.fixture(scope="module")
def rust_box() -> DockerSandbox:
    return sandbox_for(RUST)


@pytest.fixture(scope="module")
def node_box() -> DockerSandbox:
    return sandbox_for(NODE)


@pytest.fixture(scope="module")
def python_box() -> DockerSandbox:
    return sandbox_for(SHELL)


@pytest.mark.parametrize("check", definitions("go-module"), ids=lambda item: item.id)
def test_the_go_list_is_the_names_go_test_prints(
    go_box: DockerSandbox, check: CheckDefinition, tmp_path: Path
) -> None:
    held = GO_HELD if check.held_out else None
    tree, landed = landed_tree(tmp_path, GO_TOY / "tree", held)
    found = listing(check, tree, landed)
    verbose = ["go", "test", "-v", *check.argv[2:]]
    log = ran(go_box, tree, verbose, tmp_path)
    names = {n for n in printed(log, r"^=== RUN   (\S+)$") if "/" not in n}
    assert names == {item.name for item in found}
    assert unseen(recognise(check), found, log.encode()) == []


@pytest.mark.parametrize("check", definitions("rust-crate"), ids=lambda item: item.id)
def test_the_rust_list_is_the_names_cargo_test_prints_for_each_integration_binary(
    rust_box: DockerSandbox, check: CheckDefinition, tmp_path: Path
) -> None:
    held = RUST_HELD if check.held_out else None
    tree, landed = landed_tree(tmp_path, RUST_TOY / "tree", held)
    found = listing(check, tree, landed)
    log = ran(rust_box, tree, list(check.argv), tmp_path)
    blocks = {
        block.split(" ", 1)[0]: block for block in re.split(r"^\s+Running ", log, flags=re.M)[1:]
    }
    for group in {item.group for item in found}:
        assert group in blocks, (group, list(blocks))
        names = printed(blocks[group], r"^test (\S+) \.\.\. ")
        assert names == by_group(found, group)
    assert unseen(recognise(check), found, log.encode()) == []


@pytest.mark.parametrize("check", definitions("typescript-module"), ids=lambda item: item.id)
def test_the_vitest_list_is_the_names_vitest_prints(
    node_box: DockerSandbox, check: CheckDefinition, tmp_path: Path
) -> None:
    held = NODE_HELD if check.held_out else None
    tree, landed = landed_tree(tmp_path, NODE_TOY / "tree", held)
    found = listing(check, tree, landed)
    log = ran(node_box, tree, [*check.argv, "--reporter=verbose"], tmp_path)
    shown = printed(log, rf"^\s*[{VITEST_MARKS}] (\S+\.ts > .+?)(?: \d+ms)?$")
    assert shown == {f"{item.group} > {item.name}" for item in found}
    assert unseen(recognise(check), found, log.encode()) == []


def test_the_node_test_list_is_the_names_node_test_prints(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    file = "test/held/holdout.node.ts"
    check = CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": ["node", "--test", "--test-reporter=spec", file],
            "timeout_seconds": 600,
            "protected_paths": ["test/**"],
        }
    )
    tree, landed = landed_tree(tmp_path, NODE_TOY / "tree", NODE_HELD)
    found = listing(check, tree, landed)
    log = ran(node_box, tree, list(check.argv), tmp_path)
    shown = printed(log, rf"^\s*[{SPEC_MARKS}] (.+?) \([0-9.]+m?s\)$")
    assert shown == {item.name for item in found}


PYTEST_TESTS = """
import pytest


def test_plain():
    assert 2 > 1


@pytest.mark.parametrize("n", [1, 2])
def test_cases(n):
    assert n > 0


class TestGroup:
    def test_method(self):
        assert 2 > 1

    class TestNested:
        def test_deep(self):
            assert 2 > 1


@pytest.mark.skip(reason="left out")
def test_skipped():
    assert 1 > 2


@pytest.mark.skipif(True, reason="left out")
def test_skipped_by_condition():
    assert 1 > 2


@pytest.mark.xfail
def test_marked_to_fail():
    assert 1 > 2


def helper_test():
    assert 1 > 2
"""


def test_the_pytest_list_is_the_names_pytest_prints_without_the_skipped_ones(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    (tree / "tests" / "test_sample.py").write_text(PYTEST_TESTS)
    (tree / "tests" / "test_second.py").write_text("def test_other():\n    assert 2 > 1\n")
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": SHELL,
            "argv": ["python3", "-m", "pytest", "-v", "-p", "no:cacheprovider", "tests"],
            "timeout_seconds": 300,
            "protected_paths": ["tests/**"],
        }
    )
    found = listing(check, tree, [])
    log = ran(python_box, tree, list(check.argv), tmp_path)
    counted = printed(log, r"^(\S+\.py::\S+?)(?:\[.*?\])? (?:PASSED|FAILED)\b")
    assert counted == {f"{item.group}::{item.name}" for item in found}
    assert len(found) == 5
    assert unseen(recognise(check), found, log.encode()) == []


NESTED = """import { describe, it, test } from "node:test";

test("top level", () => {});

describe("group", () => {
  it("inside", () => {});
  describe("deeper", () => {
    it("deepest", () => {});
  });
});
"""


def test_node_test_prints_a_nested_test_by_its_own_title_so_only_top_level_ones_are_listed(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    (tree / "test").mkdir(parents=True)
    (tree / "test" / "nested.test.mjs").write_text(NESTED)
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": ["node", "--test", "--test-reporter=spec", "test/nested.test.mjs"],
            "timeout_seconds": 600,
            "protected_paths": ["test/**"],
        }
    )
    found = listing(check, tree, [])
    log = ran(node_box, tree, list(check.argv), tmp_path)
    shown = printed(log, rf"^\s*[{SPEC_MARKS}] (.+?) \([0-9.]+m?s\)$")
    assert {item.name for item in found} == {"top level"}
    assert {"top level", "inside", "deepest"} <= shown
    assert "group > inside" not in log


VITEST_CONFIG = """import { defineConfig } from "vitest/config";

export default defineConfig({
  test: { include: ["spec/**/*.check.ts"], coverage: { include: ["src/**"] } },
});
"""
VITEST_SPEC = """import { describe, expect, it } from "vitest";
import { shout, total } from "../src/lib.ts";

describe("sums", () => {
  it("adds", () => {
    expect(total([1, 2])).toBe(3);
  });
});

it("shouts", () => {
  expect(shout("a")).toBe("A!");
});
"""


def test_a_vitest_project_with_its_own_include_lists_what_vitest_prints(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = copy_of(NODE_TOY / "tree", tmp_path)
    (tree / "vitest.config.ts").write_text(VITEST_CONFIG)
    (tree / "spec").mkdir()
    (tree / "spec" / "extra.check.ts").write_text(VITEST_SPEC)
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": ["npx", "vitest", "run"],
            "timeout_seconds": 600,
            "protected_paths": ["spec/**", "test/**", "vitest.config.ts"],
        }
    )
    found = listing(check, tree, [])
    assert {item.group for item in found} == {"spec/extra.check.ts"}
    log = ran(node_box, tree, [*check.argv, "--reporter=verbose"], tmp_path)
    shown = printed(log, rf"^\s*[{VITEST_MARKS}] (\S+\.ts > .+?)(?: \d+ms)?$")
    assert shown == {f"{item.group} > {item.name}" for item in found}


def test_a_pytest_project_with_a_conftest_and_a_config_in_a_subdirectory_lists_what_pytest_prints(
    python_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    (tree / "pkg" / "tests").mkdir(parents=True)
    (tree / "pkg" / "pytest.ini").write_text("[pytest]\nminversion = 6.0\n")
    (tree / "pkg" / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef value():\n    return 3\n"
    )
    (tree / "pkg" / "tests" / "test_sub.py").write_text(
        "def test_uses_fixture(value):\n    assert value == 3\n\n\n"
        "class TestK:\n    def test_method(self):\n        assert 2 > 1\n"
    )
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": SHELL,
            "argv": ["python3", "-m", "pytest", "-v", "-p", "no:cacheprovider", "pkg/tests"],
            "timeout_seconds": 300,
            "protected_paths": ["pkg/**"],
        }
    )
    found = listing(check, tree, [])
    assert len(found) == 2
    log = ran(python_box, tree, list(check.argv), tmp_path)
    counted = printed(log, r"^(\S+\.py::\S+?)(?:\[.*?\])? (?:PASSED|FAILED)\b")
    assert counted == {f"{item.group}::{item.name}" for item in found}
    assert unseen(recognise(check), found, log.encode()) == []

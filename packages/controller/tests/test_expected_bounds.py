"""The listers read task-adjacent files: caps on size and count, no symlink followed, and no
input that costs more than time in proportion to its size."""

import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from expected_support import listed, tree_of

from relay_controller import expected_files
from relay_controller import expected_go as go
from relay_controller import expected_node as node
from relay_controller import expected_pytest as pytest_lister
from relay_controller import expected_rust as rust
from relay_controller import expected_tests as expected_tests_module
from relay_controller.expected_files import MAX_FILE_BYTES, Reader
from relay_domain.environments import GO, NODE, RUST, SHELL

SIZE = MAX_FILE_BYTES
SECONDS = 5.0
GO_HEAD = 'package toy\nimport "testing"\n'
VITEST = 'import { it } from "vitest";\n'


def repeat(unit: str, size: int = SIZE) -> str:
    return (unit * (size // len(unit) + 1))[:size]


HOSTILE: dict[str, tuple[Callable[[str], list[str]], list[str]]] = {
    "go": (
        go.names_in,
        [
            GO_HEAD + repeat("import ("),
            GO_HEAD + repeat("/*"),
            GO_HEAD + repeat("func TestA(t *testing.T) ("),
            GO_HEAD + repeat("func Test(("),
            GO_HEAD + repeat("`"),
            GO_HEAD + repeat("'\\"),
            GO_HEAD + repeat('"\\'),
            GO_HEAD + repeat("{"),
            repeat("import testing import ( "),
        ],
    ),
    "rust": (
        rust.names_in,
        [
            repeat("#["),
            repeat("#![cfg("),
            repeat('r#"'),
            repeat("/*"),
            repeat("'\\"),
            repeat("b'"),
            repeat("mod a {"),
            repeat("#[test] fn a() -> ("),
            repeat("#[test]\nfn a() {}\n"),
            repeat("#[x(" + "y," * 300 + ")]"),
        ],
    ),
    "node": (
        node.names_in,
        [
            VITEST + repeat("/"),
            VITEST + repeat("(/"),
            VITEST + repeat("`"),
            VITEST + repeat("`${"),
            VITEST + repeat("${`"),
            VITEST + repeat("({["),
            VITEST + repeat('it("a",'),
            VITEST + repeat('describe("a", () => {'),
            VITEST + repeat("} from 'vitest' "),
            VITEST + repeat("/["),
            VITEST + repeat('"\\'),
            VITEST + repeat(">{"),
            VITEST + repeat("}>{"),
            VITEST + repeat("a:{"),
        ],
    ),
    "pytest": (
        pytest_lister.names_in,
        [
            repeat("("),
            repeat("[["),
            repeat("def test_a(): pass\n"),
            repeat("class TestA:\n def test_a(self): pass\n"),
            repeat("@pytest.mark.parametrize('x', [1])\n"),
            repeat("x = '''"),
        ],
    ),
}
CASES = [(name, text) for name, (_, texts) in HOSTILE.items() for text in texts]


@pytest.mark.parametrize(
    ("language", "text"), CASES, ids=[f"{n}-{i}" for i, (n, _) in enumerate(CASES)]
)
def test_hostile_text_at_the_size_cap_costs_linear_time(language: str, text: str) -> None:
    started = time.monotonic()
    HOSTILE[language][0](text)
    assert time.monotonic() - started < SECONDS


def test_a_large_hostile_tree_through_the_whole_lister_stays_bounded(tmp_path: Path) -> None:
    files = {
        "go.mod": "module example.test/toy\n",
        "Cargo.toml": '[package]\nname = "toy"\n',
        "a_test.go": GO_HEAD + repeat("func Test("),
        "tests/a.rs": repeat("#[test] fn a("),
        "test/a.test.ts": VITEST + repeat("/"),
        "tests/test_a.py": repeat("("),
    }
    started = time.monotonic()
    for argv, environment in [
        (("go", "test", "./..."), GO),
        (("cargo", "test"), RUST),
        (("npx", "vitest", "run"), NODE),
        (("python3", "-m", "pytest"), SHELL),
    ]:
        assert listed(tmp_path / argv[0], files, argv, environment) == []
    assert time.monotonic() - started < SECONDS * 2


def test_a_file_over_the_size_cap_gives_no_names(tmp_path: Path) -> None:
    body = "def test_a(): pass\n"
    files = {"tests/test_big.py": body + "#" * SIZE, "tests/test_ok.py": body}
    assert listed(tmp_path, files, ("python3", "-m", "pytest"), SHELL) == [
        "tests/test_ok.py::test_a"
    ]


def test_a_file_at_the_cap_is_read(tmp_path: Path) -> None:
    files = {"tests/test_edge.py": "def test_a(): pass\n" + "#" * (SIZE - 19)}
    assert listed(tmp_path, files, ("python3", "-m", "pytest"), SHELL) == [
        "tests/test_edge.py::test_a"
    ]


def test_files_past_the_count_cap_are_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expected_files, "MAX_FILES", 3)
    files = {f"tests/test_{n}.py": f"def test_{n}(): pass\n" for n in range(10)}
    found = listed(tmp_path, files, ("python3", "-m", "pytest"), SHELL)
    assert found is not None
    assert len(found) == 3


def test_an_entry_cap_stops_the_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(expected_files, "MAX_ENTRIES", 5)
    tree = tree_of(tmp_path, {f"d/f{n}.txt": "x" for n in range(50)})
    assert len(Reader(tree).walk(lambda name: False)) <= 6


def test_a_deep_directory_is_not_walked_past_the_depth_cap(tmp_path: Path) -> None:
    path = "/".join(["d"] * (expected_files.MAX_DEPTH + 5)) + "/test_deep.py"
    files = {path: "def test_a(): pass\n", "tests/test_ok.py": "def test_b(): pass\n"}
    assert listed(tmp_path, files, ("python3", "-m", "pytest"), SHELL) == [
        "tests/test_ok.py::test_b"
    ]


def test_a_symlinked_file_is_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("def test_secret(): pass\n")
    tree = tree_of(tmp_path, {"tests/test_ok.py": "def test_a(): pass\n"})
    os.symlink(outside, tree / "tests" / "test_link.py")
    check = ("python3", "-m", "pytest")
    assert listed(tmp_path, {}, check, SHELL) == ["tests/test_ok.py::test_a"]


def test_a_symlinked_directory_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_secret.py").write_text("def test_secret(): pass\n")
    tree = tree_of(tmp_path, {"tests/test_ok.py": "def test_a(): pass\n"})
    os.symlink(outside, tree / "linked")
    os.symlink(outside, tree / "tests" / "linked")
    assert listed(tmp_path, {}, ("python3", "-m", "pytest"), SHELL) == ["tests/test_ok.py::test_a"]


def test_a_symlink_where_the_manifest_or_module_file_should_be_gives_no_list(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "go.mod").write_text("module example.test/toy\n")
    (outside / "Cargo.toml").write_text('[package]\nname = "toy"\n')
    tree = tree_of(tmp_path, {"a_test.go": GO_HEAD + "func TestA(t *testing.T) {}\n"})
    (tree / "tests").mkdir()
    (tree / "tests" / "a.rs").write_text("#[test]\nfn a() {}\n")
    os.symlink(outside / "go.mod", tree / "go.mod")
    os.symlink(outside / "Cargo.toml", tree / "Cargo.toml")
    assert listed(tmp_path, {}, ("go", "test", "./..."), GO) is None
    assert listed(tmp_path, {}, ("cargo", "test"), RUST) is None


def test_a_symlinked_tests_directory_is_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.rs").write_text("#[test]\nfn a() {}\n")
    tree = tree_of(tmp_path, {"Cargo.toml": '[package]\nname = "toy"\n'})
    os.symlink(outside, tree / "tests")
    assert listed(tmp_path, {}, ("cargo", "test"), RUST) == []


def test_a_fifo_is_not_opened(tmp_path: Path) -> None:
    tree = tree_of(tmp_path, {"tests/test_ok.py": "def test_a(): pass\n"})
    os.mkfifo(tree / "tests" / "test_fifo.py")
    started = time.monotonic()
    assert listed(tmp_path, {}, ("python3", "-m", "pytest"), SHELL) == ["tests/test_ok.py::test_a"]
    assert time.monotonic() - started < SECONDS


def test_a_file_that_is_not_utf8_reads_as_nothing(tmp_path: Path) -> None:
    tree = tree_of(tmp_path, {})
    (tree / "bad.py").write_bytes(b"def test_a(): pass\n\xff\xfe")
    assert Reader(tree).read("bad.py") is None


def test_a_symlinked_starting_directory_has_no_children(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.rs").write_text("x")
    tree = tree_of(tmp_path, {"real/b.rs": "x"})
    os.symlink(outside, tree / "tests")
    assert Reader(tree).children("tests") == []
    assert Reader(tree).children("real") == [("b.rs", False)]


def test_a_lister_that_fails_gives_no_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*arguments: object) -> None:
        raise KeyError("any failure")

    monkeypatch.setattr(expected_tests_module, "go_tests", broken)
    files = {"go.mod": "module example.test/toy\n"}
    assert listed(tmp_path, files, ("go", "test", "./..."), GO) is None

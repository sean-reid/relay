"""The names a held-out check declares, read from the stored copies and not from any tree."""

import time
from pathlib import Path

import pytest
from check_support import definition
from go_support import HELD_OUT as GO_HELD_OUT
from node_support import HELD_OUT as NODE_HELD_OUT
from rust_support import HELD_OUT as RUST_HELD_OUT

from relay_controller import expected_go, expected_node, expected_pytest, expected_rust
from relay_controller.held_out_names import MAX_NAMES, declared_names
from relay_domain.environments import GO, NODE, RUST, SHELL


def stored(root: Path, files: dict[str, str]) -> dict[str, Path]:
    found = {}
    for landing, text in files.items():
        path = root / landing.replace("/", "_")
        path.write_text(text)
        found[landing] = path
    return found


def shown(
    argv: tuple[str, ...], environment: str, files: dict[str, Path]
) -> tuple[str, ...] | None:
    found = declared_names(definition(*argv, environment=environment), files)
    return None if found is None else found.shown


def test_go_names_come_from_the_stored_file() -> None:
    files = {"holdout/api_test.go": GO_HELD_OUT / "holdout" / "api_test.go"}
    assert shown(("go", "test", "./holdout"), GO, files) == (
        "TestTotalEmpty",
        "TestTotalNegative",
        "TestShoutEmpty",
    )


def test_rust_names_come_from_the_stored_file() -> None:
    files = {"tests/holdout.rs": RUST_HELD_OUT / "tests" / "holdout.rs"}
    assert shown(("cargo", "test", "--test", "holdout"), RUST, files) == (
        "total_of_nothing_is_zero",
        "total_counts_negatives",
        "shout_of_nothing_is_a_bang",
    )


def test_vitest_names_carry_their_file_and_node_test_names_do_not() -> None:
    vitest = "test/held/holdout.test.ts"
    node = "test/held/holdout.node.ts"
    assert shown(("npx", "vitest", "run", vitest), NODE, {vitest: NODE_HELD_OUT / vitest}) == (
        f"{vitest} > total of nothing is zero",
        f"{vitest} > total counts negatives",
        f"{vitest} > shout of nothing is a bang",
    )
    assert shown(("node", "--test", node), NODE, {node: NODE_HELD_OUT / node}) == (
        "total of nothing is zero",
        "total counts negatives",
        "shout of nothing is a bang",
    )


def test_pytest_names_carry_their_file(tmp_path: Path) -> None:
    files = stored(
        tmp_path,
        {"checks/test_x.py": "def test_a(): pass\nclass TestB:\n  def test_c(self): pass\n"},
    )
    assert shown(("python3", "-m", "pytest", "checks"), SHELL, files) == (
        "checks/test_x.py::test_a",
        "checks/test_x.py::TestB::test_c",
    )


def test_a_name_the_lists_leave_out_is_still_declared() -> None:
    go = '//go:build linux\n\npackage p\n\nimport "testing"\n\nfunc TestA(t *testing.T) {}\n'
    assert expected_go.names_in(go) == []
    assert expected_go.names_in(go, certain=False) == ["TestA"]
    rust = "#[test]\n#[ignore]\nfn a() {}\n#[cfg(test)]\nmod m {\n    #[test]\n    fn b() {}\n}\n"
    assert expected_rust.names_in(rust) == []
    assert expected_rust.names_in(rust, certain=False) == ["a", "m::b"]
    py = (
        "import pytest\npytestmark = pytest.mark.skip\n"
        "@pytest.mark.skip\ndef test_a(): pass\nasync def test_b(): pass\n"
        "class TestC:\n    def __init__(self): pass\n    def test_d(self): pass\n"
    )
    assert expected_pytest.names_in(py) == []
    assert expected_pytest.names_in(py, certain=False) == ["test_a", "test_b", "TestC::test_d"]
    js = (
        "it.skip('a', () => {});\ntest.only('b', { timeout: 5 }, () => {});\n"
        "describe('c', () => { it.todo('d', () => {}); });\nit.each([1])('e', () => {});\n"
        "if (x) { it('f', () => {}); }\n"
    )
    assert expected_node.names_in(js) == []
    assert expected_node.names_in(js, certain=False) == ["a", "b", "c > d", "e", "f"]
    assert expected_node.names_in(js, nested=False, certain=False) == ["a", "b", "d", "e", "f"]


def test_names_that_are_certain_stay_as_they_were() -> None:
    go = 'package p\n\nimport "testing"\n\nfunc TestA(t *testing.T) {}\nfunc TestMain(m *testing.M) {}\n'
    assert expected_go.names_in(go) == expected_go.names_in(go, certain=False) == ["TestA"]


@pytest.mark.parametrize(
    ("argv", "environment"),
    [
        (("sh", "-c", "go test ./..."), GO),
        (("go", "test", "-json", "./..."), GO),
        (("cargo", "nextest", "run"), RUST),
        (("npm", "test"), NODE),
        (("python3", "-m", "unittest"), SHELL),
        (("go", "test", "./..."), SHELL),
    ],
)
def test_a_runner_that_is_not_recognised_gives_no_names(
    tmp_path: Path, argv: tuple[str, ...], environment: str
) -> None:
    files = stored(
        tmp_path,
        {"holdout/api_test.go": 'package p\nimport "testing"\nfunc TestA(t *testing.T) {}\n'},
    )
    assert shown(argv, environment, files) is None


def test_files_that_declare_no_name_give_none(tmp_path: Path) -> None:
    files = stored(tmp_path, {"holdout/data.go": "package p\n", "holdout/x_test.go": "package p\n"})
    assert shown(("go", "test", "./holdout"), GO, files) is None


def test_a_symlink_or_a_file_that_is_not_text_is_not_read(tmp_path: Path) -> None:
    real = tmp_path / "real_test.go"
    real.write_text('package p\nimport "testing"\nfunc TestA(t *testing.T) {}\n')
    link = tmp_path / "link_test.go"
    link.symlink_to(real)
    binary = tmp_path / "binary_test.go"
    binary.write_bytes(b"\xff\xfe func TestB")
    files = {
        "a/link_test.go": link,
        "a/binary_test.go": binary,
        "a/missing_test.go": tmp_path / "none",
    }
    assert shown(("go", "test", "./a"), GO, files) is None


def test_the_same_name_in_two_files_is_told_apart_by_its_file(tmp_path: Path) -> None:
    files = stored(
        tmp_path, {"t/test_a.py": "def test_x(): pass\n", "t/test_b.py": "def test_x(): pass\n"}
    )
    found = declared_names(definition("pytest", "t", environment=SHELL), files)
    assert found is not None
    assert found.shown == ("t/test_a.py::test_x", "t/test_b.py::test_x", "test_x")
    assert [text for text, _, _ in found.tiers[1].literals] == ["test_x"]


def test_a_huge_file_declares_a_bounded_number_of_names(tmp_path: Path) -> None:
    source = "".join(f"func Test{n}(t *testing.T) {{}}\n" for n in range(MAX_NAMES + 50))
    files = stored(tmp_path, {"a/x_test.go": f'package p\nimport "testing"\n{source}'})
    found = declared_names(definition("go", "test", "./a", environment=GO), files)
    assert found is not None
    assert len(found.shown) <= MAX_NAMES


def test_rust_tests_behind_other_test_attributes_are_declared() -> None:
    source = (
        '#[tokio::test(flavor = "multi_thread")]\nasync fn a() {}\n'
        "#[rstest]\nfn b(#[case] x: i32) {}\n"
        '#[test_case(1; "one")]\nfn c(x: i32) {}\n'
        "#[test]\nunsafe fn d() {}\n"
        "#[test]\npub async fn e() {}\n"
        "#[derive(Debug)]\nfn not_a_test() {}\n"
        "#[macros::helper]\nfn also_not() {}\n"
        '#[cfg_attr(feature = "x", test)]\nfn left_out() {}\n'
    )
    assert expected_rust.names_in(source) == []
    assert expected_rust.names_in(source, certain=False) == ["a", "b", "c", "d", "e"]


def test_go_examples_are_declared_in_a_file_that_does_not_import_testing() -> None:
    source = "package p_test\n\nfunc ExampleShout() {}\nfunc Example_second() {}\nfunc Examplelower() {}\n"
    assert expected_go.names_in(source) == []
    assert expected_go.names_in(source, certain=False) == ["ExampleShout", "Example_second"]


def test_vitest_each_tables_are_declared_with_their_titles_as_written() -> None:
    source = (
        "describe.each([1, 2])('group %i', (n) => {\n  it('works', () => {});\n});\n"
        "test.each([[1, 2]])('adds %i and %i', (a, b) => {});\n"
        "it.each`\n  a | b\n  ${1} | ${2}\n`('adds $a and $b', ({ a, b }) => {});\n"
        "test.each(cases)(name, () => {});\n"
    )
    assert expected_node.names_in(source, certain=False) == [
        "group %i > works",
        "adds %i and %i",
        "adds $a and $b",
    ]


def test_node_subtests_are_declared_by_their_own_title() -> None:
    source = (
        "import { test } from 'node:test';\n"
        "test('parent', async (t) => {\n  await t.test('child one', () => {});\n"
        "  await t.test(name, () => {});\n});\n"
    )
    assert expected_node.names_in(source, nested=False, certain=False) == ["parent", "child one"]
    assert expected_node.names_in(source, nested=False) == ["parent"]


def test_only_names_from_each_are_marked_as_table_titles() -> None:
    source = (
        "describe.each([1])('group %i', () => {\n  it('fails', () => {});\n});\n"
        "describe('plain', () => {\n  it('costs $5', () => {});\n});\n"
        "test.each([1])('adds %i', () => {});\n"
    )
    assert expected_node.declared_names_in(source) == [
        ("group %i > fails", True),
        ("plain > costs $5", False),
        ("adds %i", True),
    ]
    assert expected_node.names_in(source, certain=False) == [
        "group %i > fails",
        "plain > costs $5",
        "adds %i",
    ]


def test_a_long_each_table_is_read_to_its_end() -> None:
    rows = ", ".join(f"[{n}, {n + 1}]" for n in range(2000))
    source = f"test.each([{rows}])('adds %i and %i', () => {{}});\nit('after', () => {{}});\n"
    assert expected_node.names_in(source, certain=False) == ["adds %i and %i", "after"]


@pytest.mark.parametrize(
    "unit",
    ["it.each(", "describe('a', (", "test.each([[1]])(", "it('a', async function ("],
)
def test_a_file_of_unclosed_parentheses_is_read_in_linear_time(unit: str) -> None:
    started = time.monotonic()
    for count in (20_000, 40_000):
        expected_node.names_in(unit * count, certain=False)
    assert time.monotonic() - started < 5


def test_the_lister_prove_uses_is_the_same_for_tables_and_parentheses() -> None:
    source = "describe('a', () => { it('b', () => {}); });\n" + "it.each(" * 5
    assert expected_node.names_in("import { describe, it } from 'vitest';\n" + source) == ["a > b"]

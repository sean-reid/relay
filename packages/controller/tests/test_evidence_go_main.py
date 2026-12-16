"""Go packages whose TestMain can leave before the tests run, against the go test report."""

from pathlib import Path

import pytest
from check_support import definition

from relay_controller.evidence import incomplete
from relay_controller.evidence_go import tests_protected as protects_every_test_file
from relay_controller.expected_go import test_main_can_leave_early as can_leave
from relay_domain.environments import GO

MODULE = "example.test/toy"
PROTECTED = ("**/*_test.go",)
SKIPPING = (
    'package a\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
    "func TestMain(m *testing.M) {\n"
    '\tif os.Getenv("DB") == "" {\n\t\tos.Exit(0)\n\t}\n\tos.Exit(m.Run())\n}\n'
)
RUNNING = "func TestMain(m *testing.M) {\n\tos.Exit(m.Run())\n}\n"
CONDITIONAL = (
    "func TestMain(m *testing.M) {\n\tcode := 0\n\tif useDB {\n\t\tcode = m.Run()\n\t}\n"
    "\tos.Exit(code)\n}\n"
)
COMMENTED = (
    "func TestMain(m *testing.M) {\n\t// os.Exit(0) here would skip it\n\tos.Exit(m.Run())\n}\n"
)
HELPER = "func TestMainHelper(m *testing.M) {\n\tos.Exit(0)\n}\n"
STORED = "func TestMain(m *testing.M) {\n\tcode := m.Run()\n\tos.Exit(code)\n}\n"
STRING = 'func TestMain(m *testing.M) {\n\tprintln("os.Exit(0)")\n\tos.Exit(m.Run())\n}\n'
RETURNING = "func TestMain(m *testing.M) {\n\tif skip {\n\t\treturn\n\t}\n\tos.Exit(m.Run())\n}\n"
NONE = "func TestMain(m *testing.M) {\n\tsetup()\n}\n"


@pytest.mark.parametrize(
    ("source", "leaves"),
    [
        (SKIPPING, True),
        (CONDITIONAL, True),
        (RETURNING, True),
        (NONE, True),
        (RUNNING, False),
        (COMMENTED, False),
        (HELPER, False),
        (STORED, False),
        (STRING, False),
        ("package a\n", False),
    ],
    ids=[
        "an exit in front of the run",
        "a run in a branch",
        "a return in front of the run",
        "no run",
        "the usual exit of the run",
        "an exit in a comment",
        "a function that only starts with TestMain",
        "the code kept and then exited with",
        "an exit in a string",
        "no TestMain",
    ],
)
def test_a_test_main_that_can_leave_before_the_tests_run_is_read_from_its_body(
    source: str, leaves: bool
) -> None:
    assert can_leave(source) is leaves


def report(*packages: tuple[str, bool]) -> str:
    return "".join(
        ("=== RUN   TestX\n--- PASS: TestX (0.00s)\nPASS\n" if passed else "")
        + f"ok  \t{MODULE}/{name}\t0.01s\n"
        for name, passed in packages
    )


def tree_with(tmp_path: Path, main: str, name: str = "a") -> Path:
    tree = tmp_path / "tree"
    (tree / name).mkdir(parents=True)
    (tree / "go.mod").write_text(f"module {MODULE}\n\ngo 1.22\n")
    (tree / name / "main_test.go").write_text(main)
    return tree


def judge(tmp_path: Path, tree: Path, text: str, protected: tuple[str, ...]) -> str | None:
    stored = tmp_path / "log"
    stored.write_text(text)
    check = definition("go", "test", "-v", "./...", environment=GO, protected_paths=protected)
    return incomplete(check, tree, stored, lambda _: None)


def test_a_skipping_package_that_ran_does_not_lend_its_pass_to_a_dead_one(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, SKIPPING)
    text = report(("a", True), ("b", False), ("c", True))
    note = judge(tmp_path, tree, text, PROTECTED)
    assert note == "go test reported ok for 3 packages and its output shows PASS 2 times"


def test_a_skipping_package_with_no_pass_of_its_own_is_left_out(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, SKIPPING)
    assert judge(tmp_path, tree, report(("a", False), ("c", True)), PROTECTED) is None


def test_a_test_that_prints_after_its_pass_stays_in_its_own_package(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, RUNNING)
    text = f"PASS\ntail output\nok  \t{MODULE}/a\t0.01s\n" + report(("c", True))
    assert judge(tmp_path, tree, text, PROTECTED) is None


def test_a_test_that_prints_before_its_pass_stays_in_its_own_package(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, RUNNING)
    text = f"partial--- PASS: TestC (0.00s)\nPASS\nok  \t{MODULE}/a\t0.01s\n"
    assert judge(tmp_path, tree, text, PROTECTED) is None


def test_a_skipping_test_main_the_task_may_write_is_counted_and_the_note_says_so(
    tmp_path: Path,
) -> None:
    tree = tree_with(tmp_path, SKIPPING)
    note = judge(tmp_path, tree, report(("a", False), ("c", True)), ())
    assert note == (
        "go test reported ok for 2 packages and its output shows PASS 1 time; "
        f"{MODULE}/a has a TestMain in a file the task may write, which can leave early"
    )


def test_a_dead_package_without_a_test_main_gets_no_such_remark(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, SKIPPING)
    note = judge(tmp_path, tree, report(("a", True), ("b", False)), PROTECTED)
    assert note == "go test reported ok for 2 packages and its output shows PASS 1 time"


def test_a_held_out_test_main_is_read_where_the_overlay_puts_it(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, "package a\n")
    held = tmp_path / "held_test.go"
    held.write_text(SKIPPING)
    stored = tmp_path / "log"
    stored.write_text(report(("a", False), ("c", True)))
    check = definition("go", "test", "-v", "./...", environment=GO).model_copy(
        update={"held_out": "held/out", "feedback_pattern": "x"}
    )
    files = {"a/held_test.go": held}
    assert incomplete(check, tree, stored, lambda _: None, files) is None
    assert incomplete(check, tree, stored, lambda _: None, {}) is not None


def test_the_go_files_are_not_read_when_every_package_shows_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tree_with(tmp_path, SKIPPING)

    def boom(*_: object) -> None:
        raise AssertionError("read the test files")

    monkeypatch.setattr("relay_controller.evidence.early_exit_packages", boom)
    assert judge(tmp_path, tree, report(("a", True), ("c", True)), PROTECTED) is None


def fatal(tmp_path: Path, tree: Path, text: str, protected: tuple[str, ...]) -> bool | None:
    found = judge(tmp_path, tree, text, protected)
    return None if found is None else getattr(found, "fatal", None)


DEAD = report(("a", True), ("b", False))


@pytest.mark.parametrize(
    ("patterns", "protects"),
    [
        (("**/*_test.go",), True),
        (("**/*.go",), True),
        (("**",), True),
        (("go.mod", "**/*_test.go"), True),
        (("*_test.go",), False),
        (("**/?_test.go",), False),
        (("**/??_test.go",), False),
        (("**/[a-z]*_test.go",), False),
        (("pkg/**",), False),
        (("**/api_test.go",), False),
        (("**/[a-m]*_test.go",), False),
        ((), False),
    ],
)
def test_the_test_files_are_protected_only_when_a_pattern_covers_one_of_any_name_anywhere(
    patterns: tuple[str, ...], protects: bool
) -> None:
    assert protects_every_test_file(patterns) is protects


def test_a_dead_package_is_fatal_when_every_test_file_is_protected(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, RUNNING)
    assert fatal(tmp_path, tree, DEAD, PROTECTED) is True


def test_a_dead_package_is_fatal_beside_a_trusted_package_that_may_skip(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, SKIPPING)
    text = report(("a", False), ("b", False), ("c", True))
    assert fatal(tmp_path, tree, text, PROTECTED) is True


def test_a_dead_package_only_warns_when_the_task_may_write_test_files(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, RUNNING)
    assert fatal(tmp_path, tree, DEAD, ()) is False
    assert fatal(tmp_path, tree, DEAD, ("a/**",)) is False


def test_a_silent_package_with_a_test_main_the_task_may_write_is_fatal(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, SKIPPING)
    assert fatal(tmp_path, tree, report(("a", False), ("c", True)), ()) is True


def test_a_silent_package_beside_a_test_main_the_task_may_write_elsewhere_only_warns(
    tmp_path: Path,
) -> None:
    tree = tree_with(tmp_path, SKIPPING)
    text = report(("a", True), ("b", False))
    assert fatal(tmp_path, tree, text, ()) is False


def test_a_report_only_warns_when_the_module_is_unknown(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, RUNNING)
    (tree / "go.work").write_text("go 1.22\n")
    assert fatal(tmp_path, tree, DEAD, PROTECTED) is False


def test_a_report_only_warns_when_a_test_file_cannot_be_read(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, RUNNING)
    (tree / "a" / "odd_test.go").write_bytes(b"\xff\xfe package a\n")
    assert fatal(tmp_path, tree, DEAD, PROTECTED) is False


def test_a_report_only_warns_when_a_test_file_is_a_link(tmp_path: Path) -> None:
    tree = tree_with(tmp_path, RUNNING)
    (tree / "elsewhere.go").write_text("package a\n")
    (tree / "a" / "linked_test.go").symlink_to(tree / "elsewhere.go")
    assert fatal(tmp_path, tree, DEAD, PROTECTED) is False


def test_a_report_only_warns_when_the_walk_passes_its_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tree_with(tmp_path, RUNNING)
    assert fatal(tmp_path, tree, DEAD, PROTECTED) is True
    monkeypatch.setattr("relay_controller.expected_go.MAX_ENTRIES", 1)
    assert fatal(tmp_path, tree, DEAD, PROTECTED) is False

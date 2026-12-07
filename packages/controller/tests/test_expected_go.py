from pathlib import Path

import pytest
from expected_support import listed

from relay_controller.expected_go import constrained_name, names_in
from relay_domain.environments import GO

HEAD = 'package toy\n\nimport "testing"\n\n'
MODULE = "module example.test/toy\n\ngo 1.27\n"
UNIT = ("go", "test", "./...")


def test_top_level_tests_and_fuzz_targets_are_listed() -> None:
    source = HEAD + (
        "func TestA(t *testing.T) {}\n"
        "func Test_b(t *testing.T) {}\n"
        "func TestÄ(t *testing.T) {}\n"
        "func FuzzC(f *testing.F) {}\n"
        "func Test(t *testing.T) {}\n"
    )
    assert names_in(source) == ["TestA", "Test_b", "TestÄ", "FuzzC", "Test"]


def test_a_parameter_without_a_name_or_named_underscore_counts() -> None:
    source = HEAD + "func TestA(*testing.T) {}\nfunc TestB(_ *testing.T) {}\n"
    assert names_in(source) == ["TestA", "TestB"]


@pytest.mark.parametrize(
    "declaration",
    [
        "func TestMain(m *testing.M) {}",
        "func Testfoo(t *testing.T) {}",
        "func TestA(t *testing.B) {}",
        "func TestA(t testing.T) {}",
        "func TestA(t *testing.T) error { return nil }",
        "func TestA[T any](t *testing.T) {}",
        "func TestA(t *testing.T, n int) {}",
        "func (s S) TestA(t *testing.T) {}",
        "func BenchmarkA(b *testing.B) {}",
        "func ExampleA() {}",
        "func FuzzA(t *testing.T) {}",
        "func TestA(f *testing.F) {}",
        "func helper(t *testing.T) {}",
    ],
)
def test_what_go_does_not_run_as_a_test_is_left_out(declaration: str) -> None:
    assert names_in(HEAD + declaration + "\n") == []


def test_a_function_inside_another_is_left_out() -> None:
    source = HEAD + "func TestA(t *testing.T) {\n\tf := func() { }\n}\nvar x = struct{}{}\n"
    source += "func init() {\n\tfunc TestB(t *testing.T) {}\n}\n"
    assert names_in(source) == ["TestA"]


def test_comments_and_strings_with_test_text_give_no_names() -> None:
    source = (
        HEAD
        + "// func TestComment(t *testing.T) {}\n"
        + "/* func TestBlock(t *testing.T) {} */\n"
        + 'var s = "func TestString(t *testing.T) {}"\n'
        + "var r = `\nfunc TestRaw(t *testing.T) {}\n`\n"
        + "var c = '\"'\nfunc TestReal(t *testing.T) {}\n"
    )
    assert names_in(source) == ["TestReal"]


def test_an_import_under_another_name_is_followed() -> None:
    source = 'package toy\n\nimport tt "testing"\n\nfunc TestA(t *tt.T) {}\nfunc TestB(t *testing.T) {}\n'
    assert names_in(source) == ["TestA"]


def test_a_grouped_import_is_read() -> None:
    source = 'package toy\n\nimport (\n\t"fmt"\n\t"testing"\n)\n\nfunc TestA(t *testing.T) { fmt.Println() }\n'
    assert names_in(source) == ["TestA"]


@pytest.mark.parametrize("clause", ['import . "testing"', 'import _ "testing"'])
def test_a_dot_or_blank_import_of_testing_gives_no_names(clause: str) -> None:
    assert names_in(f"package toy\n\n{clause}\n\nfunc TestA(t *testing.T) {{}}\n") == []


def test_a_file_that_never_imports_testing_gives_no_names() -> None:
    assert names_in("package toy\n\nfunc TestA(t *testing.T) {}\n") == []


@pytest.mark.parametrize(
    "header",
    [
        "//go:build linux\n\n",
        "//go:build ignore\n// +build ignore\n\n",
        "// +build integration\n\n",
        "// Copyright\n//go:build !windows\n\npackage toy\n",
    ],
)
def test_a_file_with_a_build_constraint_gives_no_names(header: str) -> None:
    body = HEAD if "package" not in header else 'import "testing"\n'
    source = header + body + "func TestA(t *testing.T) {}\n"
    assert names_in(source) == []


def test_a_constraint_after_the_package_clause_is_only_a_comment() -> None:
    source = HEAD + "//go:build linux\nfunc TestA(t *testing.T) {}\n"
    assert names_in(source) == ["TestA"]


@pytest.mark.parametrize(
    ("name", "constrained"),
    [
        ("a_linux_test.go", True),
        ("a_amd64_test.go", True),
        ("a_linux_arm64_test.go", True),
        ("a_windows_amd64_test.go", True),
        ("a_wasip1_test.go", True),
        ("linux_test.go", False),
        ("a_test.go", False),
        ("a_unix_test.go", False),
        ("a_linuxish_test.go", False),
        ("a_b_test.go", False),
    ],
)
def test_goos_and_goarch_suffixes_are_constraints(name: str, constrained: bool) -> None:
    assert constrained_name(name) is constrained


def files(**extra: str) -> dict[str, str]:
    return {"go.mod": MODULE, **extra}


def test_a_constrained_file_name_is_skipped_in_a_tree(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    found = listed(tmp_path, files(**{"a_test.go": source, "a_linux_test.go": source}), UNIT, GO)
    assert found == ["example.test/toy::TestA"]


def test_packages_are_named_by_import_path(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    tree = files(**{"a_test.go": source, "cmd/x/x_test.go": source, "x/y/z_test.go": source})
    assert listed(tmp_path, tree, UNIT, GO) == [
        "example.test/toy::TestA",
        "example.test/toy/cmd/x::TestA",
        "example.test/toy/x/y::TestA",
    ]


def test_vendor_testdata_hidden_and_nested_module_directories_are_left_out(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    tree = files(
        **{
            "vendor/dep/dep_test.go": source,
            "testdata/t_test.go": source,
            ".hidden/h_test.go": source,
            "_skip/s_test.go": source,
            "inner/go.mod": "module inner\n",
            "inner/i_test.go": source,
            "_underscore_test.go": source,
            "real_test.go": source,
        }
    )
    assert listed(tmp_path, tree, UNIT, GO) == ["example.test/toy::TestA"]


def test_only_trusted_files_are_read(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    tree = files(**{"a_test.go": source, "b_test.go": source.replace("TestA", "TestB")})
    assert listed(tmp_path, tree, UNIT, GO, protected=("a_test.go",)) == ["example.test/toy::TestA"]
    assert listed(tmp_path / "again", tree, UNIT, GO, protected=(), landed=("b_test.go",)) == [
        "example.test/toy::TestB"
    ]
    assert listed(tmp_path / "none", tree, UNIT, GO, protected=()) == []


def test_package_arguments_narrow_the_list(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    tree = files(**{"a_test.go": source, "cmd/x/x_test.go": source, "cmd/y/y_test.go": source})
    root = ("go", "test", "-count=1", "-v", "-race", "-timeout", "30s")
    assert listed(tmp_path / "0", tree, root, GO) == ["example.test/toy::TestA"]
    assert listed(tmp_path / "1", tree, (*root, "./cmd/x"), GO) == ["example.test/toy/cmd/x::TestA"]
    assert listed(tmp_path / "2", tree, (*root, "./cmd/..."), GO) == [
        "example.test/toy/cmd/x::TestA",
        "example.test/toy/cmd/y::TestA",
    ]
    assert listed(tmp_path / "3", tree, (*root, "example.test/toy/cmd/y"), GO) == [
        "example.test/toy/cmd/y::TestA"
    ]
    assert listed(tmp_path / "4", tree, (*root, "./cmd/x", "./cmd/y"), GO) == [
        "example.test/toy/cmd/x::TestA",
        "example.test/toy/cmd/y::TestA",
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        ("-run", "TestA"),
        ("-run=TestA",),
        ("-skip", "TestA"),
        ("-fuzz=FuzzA",),
        ("-list", "."),
        ("-bench=."),
        ("-args", "-test.run=X"),
        ("-C", "sub"),
        ("fmt",),
        ("github.com/other/mod",),
        ("./sub...",),
        ("../escape",),
        ("./vendor/dep",),
        ("-c",),
        ("-exec", "echo"),
    ],
)
def test_arguments_that_select_by_anything_else_give_no_list(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    assert listed(tmp_path, files(**{"a_test.go": source}), ("go", "test", *arguments), GO) is None


def test_a_workspace_or_a_missing_module_gives_no_list(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    assert (
        listed(tmp_path / "w", files(**{"a_test.go": source, "go.work": "go 1.27\n"}), UNIT, GO)
        is None
    )
    assert listed(tmp_path / "m", {"a_test.go": source}, UNIT, GO) is None


def test_a_package_with_a_test_file_that_is_not_utf8_gives_no_names(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    tree = files(**{"a_test.go": source, "sub/c_test.go": source})
    (tmp_path / "tree" / "sub").mkdir(parents=True, exist_ok=True)
    bad = tmp_path / "tree" / "sub" / "bad_test.go"
    bad.write_bytes(b"package toy\n\xff\xfe func TestB() {}")
    assert listed(tmp_path, tree, UNIT, GO) == ["example.test/toy::TestA"]


MAIN = HEAD + "func TestMain(m *testing.M) { os.Exit(m.Run()) }\n"


def test_a_package_that_declares_test_main_lists_nothing(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    tree = files(
        **{
            "a_test.go": source,
            "b_test.go": MAIN,
            "other/o_test.go": source,
            "other/main_test.go": MAIN.replace("package toy", "package other_test"),
            "free/f_test.go": source,
        }
    )
    assert listed(tmp_path, tree, UNIT, GO) == ["example.test/toy/free::TestA"]


def test_test_main_in_an_untrusted_or_constrained_file_still_decides(tmp_path: Path) -> None:
    source = HEAD + "func TestA(t *testing.T) {}\n"
    tree = files(**{"a_test.go": source, "z_linux_test.go": MAIN, "free/f_test.go": source})
    assert listed(tmp_path / "1", tree, UNIT, GO) == ["example.test/toy/free::TestA"]
    tree = files(**{"a_test.go": source, "main_test.go": MAIN})
    assert listed(tmp_path / "2", tree, UNIT, GO, protected=("a_test.go",)) == []


def test_a_test_main_in_a_comment_or_string_does_not_count(tmp_path: Path) -> None:
    text = '// func TestMain(m *testing.M) {}\nvar s = "func TestMain("\n'
    source = HEAD + text + "func TestA(t *testing.T) {}\n"
    assert listed(tmp_path, files(**{"a_test.go": source}), UNIT, GO) == ["example.test/toy::TestA"]

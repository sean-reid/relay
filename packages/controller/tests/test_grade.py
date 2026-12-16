"""`relay-controller grade` over small real repositories, run on this machine with real pytest."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest
from grade_support import BUGGY, FIXED, OLD_TEST, PYTEST, history
from prove_support import digest

from relay_controller.grade import GradeError, _changed, grade
from relay_controller.grade_report import Grade, Grading
from relay_controller.grade_select import python_tests, select
from relay_controller.main import main
from relay_controller.prove_classify import Kind
from relay_controller.runners import reporting
from relay_controller.workspace import Change, Workspace
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.environments import GO, SHELL
from relay_domain.testfiles import Language, Role, go_test_functions, role


def graded(root: Path, scratch: Path, head: dict[str, str | None], **more: object) -> Grading:
    repo, first, last = history(root / "repo", head)
    return grade(repo.root, first, last, PYTEST, scratch, **more)  # type: ignore[arg-type]


def one(grading: Grading, test: str | None = None) -> Grade:
    (found,) = [item for item in grading.findings if item.test == test]
    return found.grade


def test_a_test_that_fails_an_assertion_at_base_and_passes_at_head_means_something(
    tmp_path: Path,
) -> None:
    test = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": FIXED, "tests/test_add.py": test}
    )
    assert one(grading, "test_add") == Grade.MEANINGFUL
    assert [run.classification for run in grading.runs] == [Kind.FAILS, Kind.PASSES]
    assert grading.exit_code == 0


def test_a_test_that_already_passes_at_base_proves_nothing_about_the_change(
    tmp_path: Path,
) -> None:
    test = "from calc import add\n\n\ndef test_zero():\n    assert add(0, 0) == 0\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": FIXED, "tests/test_zero.py": test}
    )
    assert one(grading, "test_zero") == Grade.PASSES_AT_BASE
    assert grading.exit_code != 0


def test_a_test_that_fails_at_head_cannot_be_judged(tmp_path: Path) -> None:
    test = "from calc import add\n\n\ndef test_wrong():\n    assert add(1, 2) == 4\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": FIXED, "tests/test_wrong.py": test}
    )
    assert one(grading, "test_wrong") == Grade.FAILS_AT_HEAD
    assert grading.runs[1].classification is Kind.FAILS


def test_a_test_that_cannot_import_code_that_does_not_exist_yet_is_the_weaker_signal(
    tmp_path: Path,
) -> None:
    code = FIXED + "\n\ndef mul(a, b):\n    return a * b\n"
    test = "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": code, "tests/test_mul.py": test}
    )
    assert one(grading, "test_mul") == Grade.FAILS_TO_LOAD
    assert grading.runs[0].classification is Kind.WRONG_REASON
    assert grading.runs[0].reason == "pytest broke before or while collecting tests"


def test_a_test_that_imports_a_module_that_does_not_exist_yet_in_its_body_means_something(
    tmp_path: Path,
) -> None:
    test = "def test_mul():\n    from calc.more import mul\n\n    assert mul(2, 3) == 6\n"
    head: dict[str, str | None] = {
        "calc/__init__.py": FIXED,
        "calc/more.py": "def mul(a, b):\n    return a * b\n",
        "tests/test_mul.py": test,
    }
    grading = graded(tmp_path, tmp_path / "s", head)
    assert one(grading, "test_mul") == Grade.MEANINGFUL
    assert [run.classification for run in grading.runs] == [Kind.FAILS, Kind.PASSES]


def test_each_file_is_judged_on_its_own_when_one_of_them_does_not_import(tmp_path: Path) -> None:
    code = FIXED + "\n\ndef mul(a, b):\n    return a * b\n"
    grading = graded(
        tmp_path,
        tmp_path / "s",
        {
            "calc/__init__.py": code,
            "tests/test_add.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
            "tests/test_mul.py": "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n",
        },
    )
    assert one(grading, "test_add") == Grade.MEANINGFUL
    assert one(grading, "test_mul") == Grade.FAILS_TO_LOAD


def test_a_conftest_the_head_adds_comes_with_its_tests_and_source_does_not(
    tmp_path: Path,
) -> None:
    conftest = "import pytest\n\n\n@pytest.fixture\ndef three():\n    return 3\n"
    test = "from calc import add\n\n\ndef test_fixture(three):\n    assert add(1, 2) == three\n"
    grading = graded(
        tmp_path,
        tmp_path / "s",
        {"calc/__init__.py": FIXED, "tests/conftest.py": conftest, "tests/test_fix.py": test},
    )
    assert one(grading, "test_fixture") == Grade.MEANINGFUL
    assert [item.path for item in grading.findings] == ["tests/test_fix.py"]


def test_the_merge_base_is_the_fork_point_not_the_tip_of_the_base_branch(tmp_path: Path) -> None:
    repo, fork, last = history(
        tmp_path / "repo",
        {
            "calc/__init__.py": FIXED,
            "tests/test_add.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        },
    )
    repo.git("checkout", "--quiet", "main")
    repo.write("calc/__init__.py", "def add(a, b):\n    return 3\n")
    tip = repo.commit("main moves on")
    grading = grade(repo.root, tip, last, PYTEST, tmp_path / "s")
    assert grading.merge_base == fork
    assert one(grading, "test_add") == Grade.MEANINGFUL


def test_a_deleted_test_file_is_not_judged_and_nothing_runs(tmp_path: Path) -> None:
    grading = graded(tmp_path, tmp_path / "s", {"tests/test_old.py": None})
    assert [(item.path, item.grade, item.reason) for item in grading.findings] == [
        ("tests/test_old.py", Grade.NOT_JUDGED, "deleted at head")
    ]
    assert grading.runs == []
    assert grading.exit_code != 0


def test_a_renamed_test_file_is_not_judged_under_either_name(tmp_path: Path) -> None:
    grading = graded(
        tmp_path, tmp_path / "s", {"tests/test_old.py": None, "tests/test_older.py": OLD_TEST}
    )
    assert {(item.path, item.grade) for item in grading.findings} == {
        ("tests/test_old.py", Grade.NOT_JUDGED),
        ("tests/test_older.py", Grade.NOT_JUDGED),
    }
    assert grading.runs == []


def test_a_change_with_no_test_file_runs_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, first, last = history(tmp_path / "repo", {"calc/__init__.py": FIXED})
    code = main(
        [
            "grade",
            str(repo.root),
            "--base",
            first,
            "--head",
            last,
            "--runner",
            "local",
            "--",
            *PYTEST,
        ]
    )
    assert code == 6
    assert "no test was added or changed" in capsys.readouterr().out


def test_an_inline_rust_test_is_reported_as_not_judged(tmp_path: Path) -> None:
    repo, first, last = history(
        tmp_path / "repo",
        {
            "src/lib.rs": "pub fn one() -> i32 { 1 }\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn it() {}\n}\n"
        },
        {"src/lib.rs": "pub fn one() -> i32 { 1 }\n"},
    )
    grading = grade(
        repo.root, first, last, ("cargo", "test"), tmp_path / "s", language=Language.RUST
    )
    (found,) = grading.findings
    assert (found.path, found.grade) == ("src/lib.rs", Grade.NOT_JUDGED)
    assert grading.runs == []


def test_grading_writes_nothing_to_the_repository(tmp_path: Path) -> None:
    repo, first, last = history(
        tmp_path / "repo",
        {
            "calc/__init__.py": FIXED,
            "tests/test_add.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        },
    )
    before = (repo.snapshot(), digest(repo.root))
    grade(repo.root, first, last, PYTEST, tmp_path / "s")
    assert (repo.snapshot(), digest(repo.root)) == before


def test_tests_in_two_languages_need_a_language_to_choose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = {
        "tests/test_new.py": "def test_new():\n    assert True\n",
        "x_test.go": "package x\n",
    }
    repo, first, last = history(tmp_path / "repo", head)
    arguments = ["grade", str(repo.root), "--base", first, "--head", last, "--runner", "local"]
    assert main([*arguments, "--", *PYTEST]) == 2
    assert "pass --language to choose one" in capsys.readouterr().err
    assert main([*arguments, "--language", "python", "--", *PYTEST]) == 1
    assert "already passes at base" in capsys.readouterr().out


def test_a_revision_that_is_not_there_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _, last = history(tmp_path / "repo", {"notes.txt": "x"})
    with pytest.raises(GradeError, match="nowhere is not a commit"):
        grade(repo.root, "nowhere", last, PYTEST, tmp_path / "s")
    code = main(["grade", str(repo.root), "--base", "nowhere", "--runner", "local", "--", "true"])
    assert code == 2
    assert "nowhere is not a commit" in capsys.readouterr().err


def test_the_json_names_each_test_and_each_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, first, last = history(
        tmp_path / "repo",
        {
            "calc/__init__.py": FIXED,
            "tests/test_add.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        },
    )
    arguments = ["grade", str(repo.root), "--base", first, "--head", last, "--runner", "local"]
    assert main([*arguments, "--json", "--", *PYTEST]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["outcome"] == "meaningful"
    assert document["exit_code"] == 0
    assert [run["where"] for run in document["runs"]] == ["base", "head"]
    assert document["tests"] == [
        {
            "path": "tests/test_add.py",
            "test": "test_add",
            "grade": "meaningful",
            "reason": "failed at base",
        }
    ]
    assert BUGGY not in json.dumps(document)


@pytest.mark.parametrize(
    ("language", "path", "found"),
    [
        (Language.PYTHON, "tests/test_a.py", Role.TEST),
        (Language.PYTHON, "pkg/b_test.py", Role.TEST),
        (Language.PYTHON, "tests/conftest.py", Role.SUPPORT),
        (Language.PYTHON, "conftest.py", Role.SUPPORT),
        (Language.PYTHON, "tests/data/case.json", Role.SUPPORT),
        (Language.PYTHON, "pkg/helpers.py", None),
        (Language.PYTHON, "node_modules/x/test_a.py", None),
        (Language.GO, "pkg/a_test.go", Role.TEST),
        (Language.GO, "pkg/testdata/in.txt", Role.SUPPORT),
        (Language.GO, "pkg/a.go", None),
        (Language.RUST, "crates/x/tests/api.rs", Role.TEST),
        (Language.RUST, "crates/x/tests/common/mod.rs", Role.SUPPORT),
        (Language.RUST, "crates/x/src/lib.rs", None),
        (Language.NODE, "src/a.test.ts", Role.TEST),
        (Language.NODE, "src/__snapshots__/a.snap", Role.SUPPORT),
        (Language.NODE, "src/a.ts", None),
    ],
)
def test_test_files_and_their_support_files_are_told_from_source(
    language: Language, path: str, found: Role | None
) -> None:
    assert role(path, language) is found


@pytest.mark.parametrize(
    ("argv", "wanted"),
    [
        (("pytest", "tests"), ("pytest", "--continue-on-collection-errors", "-v", "tests")),
        (("pytest", "-q"), ("pytest", "--continue-on-collection-errors", "-q")),
        (("go", "test", "./..."), ("go", "test", "-v", "./...")),
        (("go", "test", "-v"), ("go", "test", "-v")),
        (("sh", "-c", "pytest"), ("sh", "-c", "pytest")),
    ],
)
def test_the_command_is_made_to_name_each_test_only_where_it_can_be_done_safely(
    argv: tuple[str, ...], wanted: tuple[str, ...]
) -> None:
    environment = GO if argv[0] == "go" else SHELL
    definition = CheckDefinition(
        id="grade",
        adapter=CheckAdapter.COMMAND,
        version=1,
        environment=environment,
        argv=argv,
        timeout_seconds=30,
    )
    assert reporting(definition) == wanted


ADD = "from calc import add\n\n\n"
ONLY_NEW = ADD + "def test_old_one():\n    assert add(0, 0) == 0\n"


def run(
    tmp_path: Path,
    head: Mapping[str, str | None],
    base: Mapping[str, str | None] | None = None,
    *command: str,
) -> Grading:
    repo, first, last = history(tmp_path / "repo", head, base)
    return grade(repo.root, first, last, command or PYTEST, tmp_path / "s")


def grades(grading: Grading) -> dict[str, Grade]:
    return {item.name: item.grade for item in grading.findings}


def test_only_the_tests_the_change_adds_or_edits_are_graded(tmp_path: Path) -> None:
    kept = ADD + "def test_kept():\n    assert add(0, 0) == 0\n"
    base = {"tests/test_calc.py": kept}
    head = {
        "calc/__init__.py": FIXED,
        "tests/test_calc.py": kept + "\n\ndef test_added():\n    assert add(1, 2) == 3\n",
    }
    grading = run(tmp_path, head, base)
    assert grades(grading) == {"tests/test_calc.py::test_added": Grade.MEANINGFUL}
    assert grading.untouched == 1
    assert grading.exit_code == 0


def test_an_edited_test_is_graded_and_a_decorator_counts_as_an_edit(tmp_path: Path) -> None:
    base = {
        "tests/test_calc.py": ADD
        + "def test_a():\n    assert add(0, 0) == 0\n\n\ndef test_b():\n    assert add(0, 0) == 0\n"
    }
    head = {
        "calc/__init__.py": FIXED,
        "tests/test_calc.py": ADD
        + "import pytest\n\n\ndef test_a():\n    assert add(1, 2) == 3\n\n\n@pytest.mark.skip\ndef test_b():\n    assert add(0, 0) == 0\n",
    }
    found = grades(run(tmp_path, head, base))
    assert found["tests/test_calc.py::test_a"] is Grade.MEANINGFUL
    assert found["tests/test_calc.py::test_b"] is Grade.UNREADABLE


def test_a_changed_helper_with_no_changed_test_is_not_judged(tmp_path: Path) -> None:
    body = "def test_a():\n    assert helper() == 0\n"
    base = {"tests/test_calc.py": "def helper():\n    return 0\n\n\n" + body}
    head = {"tests/test_calc.py": "def helper():\n    return 1 - 1\n\n\n" + body}
    grading = run(tmp_path, head, base)
    assert grades(grading) == {"tests/test_calc.py": Grade.NOT_JUDGED}
    assert "constant, fixture, helper or import" in grading.findings[0].reason
    assert grading.exit_code == 6


def test_a_failing_test_that_prints_another_tests_result_line_is_unreadable(tmp_path: Path) -> None:
    test = (
        ADD
        + 'def test_x():\n    print("tests/test_f.py::test_x PASSED")\n    assert add(1, 2) == 3\n'
    )
    grading = run(tmp_path, {"calc/__init__.py": FIXED, "tests/test_f.py": test})
    assert grades(grading) == {"tests/test_f.py::test_x": Grade.UNREADABLE}
    assert "disagrees with itself" in grading.findings[0].reason


def test_a_run_whose_log_names_no_test_is_meaningful_only_against_the_original_base(
    tmp_path: Path,
) -> None:
    head = {
        "calc/__init__.py": FIXED,
        "tests/test_new.py": ADD + "def test_n():\n    assert add(1, 2) == 3\n",
    }
    for flags in (("-q",), ("-xq",)):
        grading = run(tmp_path / "-".join(flags), head, None, *PYTEST, *flags)
        assert grades(grading) == {"tests/test_new.py": Grade.MEANINGFUL}
        assert [run_line.where for run_line in grading.runs] == ["base", "head", "unchanged base"]


def test_a_run_that_fails_at_base_without_the_new_tests_too_is_unreadable(tmp_path: Path) -> None:
    broken = {"tests/test_old.py": ADD + "def test_old():\n    assert add(1, 2) == 3\n"}
    head = {
        "calc/__init__.py": FIXED,
        "tests/test_new.py": ADD + "def test_n():\n    assert add(1, 2) == 3\n",
    }
    grading = run(tmp_path, head, broken, *PYTEST, "-q")
    assert grades(grading) == {"tests/test_new.py": Grade.UNREADABLE}
    assert "fails without the head's tests too" in grading.findings[0].reason


def test_a_test_that_fails_to_import_does_not_count_as_meaningful(tmp_path: Path) -> None:
    head = {
        "calc/__init__.py": FIXED + "\n\ndef mul(a, b):\n    return a * b\n",
        "tests/test_mul.py": "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n",
        "pyproject.toml": "[project]\nname = 'x'\n",
    }
    grading = run(tmp_path, head)
    assert grades(grading) == {"tests/test_mul.py::test_mul": Grade.FAILS_TO_LOAD}
    assert grading.exit_code == 6
    assert any("pyproject.toml" in note for note in grading.notes)


def test_the_support_files_laid_over_the_base_are_listed(tmp_path: Path) -> None:
    head = {
        "calc/__init__.py": FIXED,
        "tests/helpers.py": "VALUE = 3\n",
        "tests/test_h.py": ADD
        + "from tests.helpers import VALUE\n\n\ndef test_h():\n    assert add(1, 2) == VALUE\n",
    }
    grading = run(tmp_path, head, {"tests/__init__.py": ""})
    assert grading.support == ["tests/helpers.py"]


def test_other_languages_test_files_are_not_judged_when_a_language_is_chosen(
    tmp_path: Path,
) -> None:
    head = {"tests/test_new.py": "def test_new():\n    assert True\n", "x_test.go": "package x\n"}
    repo, first, last = history(tmp_path / "repo", head)
    grading = grade(repo.root, first, last, PYTEST, tmp_path / "s", language=Language.PYTHON)
    assert grades(grading)["x_test.go"] is Grade.NOT_JUDGED


def test_a_test_that_times_out_at_base_says_so(tmp_path: Path) -> None:
    test = (
        ADD + "import time\n\n\ndef test_slow():\n    if add(1, 2) != 3:\n        time.sleep(60)\n"
    )
    repo, first, last = history(
        tmp_path / "repo", {"calc/__init__.py": FIXED, "tests/test_slow.py": test}
    )
    grading = grade(repo.root, first, last, PYTEST, tmp_path / "s", timeout_seconds=3)
    assert grades(grading) == {"tests/test_slow.py::test_slow": Grade.UNREADABLE}
    assert "timed out" in grading.findings[0].reason


def test_skip_xfail_parameters_and_classes_are_each_read(tmp_path: Path) -> None:
    test = (
        "import pytest\n\nfrom calc import add\n\n\n"
        "@pytest.mark.skip\ndef test_skipped():\n    assert add(1, 2) == 3\n\n\n"
        "@pytest.mark.xfail\ndef test_expected_failure():\n    assert add(1, 2) == 4\n\n\n"
        "@pytest.mark.parametrize('a', [1, 2])\ndef test_param(a):\n    assert add(a, 1) == a + 1\n\n\n"
        "class TestGroup:\n    def test_method(self):\n        assert add(1, 2) == 3\n"
    )
    found = grades(run(tmp_path, {"calc/__init__.py": FIXED, "tests/test_mix.py": test}))
    assert found == {
        "tests/test_mix.py::test_skipped": Grade.UNREADABLE,
        "tests/test_mix.py::test_expected_failure": Grade.UNREADABLE,
        "tests/test_mix.py::test_param[1]": Grade.MEANINGFUL,
        "tests/test_mix.py::test_param[2]": Grade.MEANINGFUL,
        "tests/test_mix.py::TestGroup::test_method": Grade.MEANINGFUL,
    }


def test_go_names_exclude_testmain_and_lowercase_continuations() -> None:
    source = "func TestA(t *testing.T) {\n}\n\nfunc TestMain(m *testing.M) {\n}\n\nfunc Testify() {\n}\n\nfunc Test_b(t *testing.T) {\n}\n"
    assert sorted(go_test_functions(source)) == ["TestA", "Test_b"]


def test_the_exit_code_is_one_when_a_test_passes_at_base_beside_a_meaningful_one(
    tmp_path: Path,
) -> None:
    both = (
        ADD
        + "def test_n():\n    assert add(1, 2) == 3\n\n\ndef test_z():\n    assert add(0, 0) == 0\n"
    )
    grading = run(tmp_path, {"calc/__init__.py": FIXED, "tests/test_b.py": both})
    assert grading.exit_code == 1
    assert grading.outcome == "problems"


def test_an_unexpected_error_exits_three_and_a_bad_timeout_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, first, _last = history(tmp_path / "repo", {"notes.txt": "x"})
    arguments = ["grade", str(repo.root), "--base", first, "--runner", "local"]
    with pytest.raises(SystemExit):
        main([*arguments, "--timeout", "0", "--", "true"])
    assert "between 1 and" in capsys.readouterr().err

    def explode(*_: object, **__: object) -> Grading:
        raise RuntimeError("boom")

    monkeypatch.setattr("relay_controller.grade_main.grade", explode)
    assert main([*arguments, "--", "true"]) == 3
    assert "RuntimeError: boom" in capsys.readouterr().err


def test_a_form_feed_or_line_separator_in_the_file_does_not_hide_an_edit(tmp_path: Path) -> None:
    for number, mark in enumerate(("\x0c", chr(0x2028))):
        top = f"# note {mark}\n{ADD}"
        base = {"tests/test_f.py": top + "def test_a():\n    assert add(0, 0) == 0\n"}
        head = {
            "calc/__init__.py": FIXED,
            "tests/test_f.py": top + "def test_a():\n    assert add(1, 2) == 3\n",
        }
        grading = run(tmp_path / str(number), head, base)
        assert grades(grading) == {"tests/test_f.py::test_a": Grade.MEANINGFUL}


def test_a_unittest_class_makes_the_whole_file_graded_with_a_note(tmp_path: Path) -> None:
    case = (
        "import unittest\n\nfrom calc import add\n\n\nclass Calc(unittest.TestCase):\n"
        "    def test_zero(self):\n        self.assertEqual(add(0, 0), 0)\n"
    )
    head = {
        "calc/__init__.py": FIXED,
        "tests/test_u.py": case
        + "\n    def test_sum(self):\n        self.assertEqual(add(1, 2), 3)\n",
    }
    grading = run(tmp_path, head, {"tests/test_u.py": case})
    assert grades(grading) == {
        "tests/test_u.py::Calc::test_zero": Grade.PASSES_AT_BASE,
        "tests/test_u.py::Calc::test_sum": Grade.MEANINGFUL,
    }
    assert any("tests/test_u.py" in note and "in full" in note for note in grading.notes)
    assert grading.exit_code == 1


def test_a_nested_class_and_an_inherited_test_are_graded_in_full(tmp_path: Path) -> None:
    text = (
        ADD + "class TestBase:\n    def test_inherited(self):\n        assert add(0, 0) == 0\n\n\n"
        "class TestChild(TestBase):\n    pass\n"
    )
    head = {"calc/__init__.py": FIXED, "tests/test_i.py": text}
    grading = run(tmp_path, head)
    assert set(grades(grading)) == {
        "tests/test_i.py::TestBase::test_inherited",
        "tests/test_i.py::TestChild::test_inherited",
    }


CASES = (
    ADD
    + "import pytest\n\n\n@pytest.mark.parametrize(('a', 'b', 'want'), [{}])\n"
    + "def test_p(a, b, want):\n    assert add(a, b) == want\n"
)


def test_adding_a_case_to_a_parametrize_list_grades_only_the_new_id(tmp_path: Path) -> None:
    base = {"tests/test_p.py": CASES.format("(0, 0, 0)")}
    head = {"calc/__init__.py": FIXED, "tests/test_p.py": CASES.format("(0, 0, 0), (1, 2, 3)")}
    grading = run(tmp_path, head, base)
    assert grades(grading) == {"tests/test_p.py::test_p[1-2-3]": Grade.MEANINGFUL}
    assert grading.exit_code == 0
    assert [line.where for line in grading.runs] == ["base", "head", "unchanged base"]


def test_a_changed_module_constant_leaves_its_tests_not_judged(tmp_path: Path) -> None:
    body = "def test_c():\n    assert add(*PAIR) == 3\n"
    base = {"tests/test_c.py": f"{ADD}PAIR = (1, 1)\n\n\n{body}"}
    head = {"calc/__init__.py": FIXED, "tests/test_c.py": f"{ADD}PAIR = (1, 2)\n\n\n{body}"}
    grading = run(tmp_path, head, base)
    assert grades(grading) == {"tests/test_c.py": Grade.NOT_JUDGED}
    assert "constant, fixture, helper or import" in grading.findings[0].reason


def test_a_changed_helper_beside_a_changed_test_is_noted(tmp_path: Path) -> None:
    base = {
        "tests/test_c.py": f"{ADD}PAIR = (1, 1)\n\n\ndef test_c():\n    assert add(*PAIR) == 2\n"
    }
    head = {
        "calc/__init__.py": FIXED,
        "tests/test_c.py": f"{ADD}PAIR = (1, 2)\n\n\ndef test_c():\n    assert add(*PAIR) == 3\n"
        "\n\ndef test_d():\n    assert add(1, 2) == 3\n",
    }
    grading = run(tmp_path, head, base)
    assert any("module-level" in note for note in grading.notes)


def test_a_teardown_error_after_a_pass_is_an_error_at_head(tmp_path: Path) -> None:
    test = (
        "import pytest\n\nfrom calc import add\n\n\n@pytest.fixture\ndef boom():\n    yield\n"
        "    raise RuntimeError('teardown')\n\n\ndef test_t(boom):\n    assert add(1, 2) == 3\n"
    )
    grading = run(tmp_path, {"calc/__init__.py": FIXED, "tests/test_t.py": test})
    assert grades(grading) == {"tests/test_t.py::test_t": Grade.FAILS_AT_HEAD}


def test_a_source_the_parser_cannot_take_is_one_the_selector_cannot_read() -> None:
    assert python_tests("1+" * 524287 + "1") is None
    assert select(Language.PYTHON, None, "-" * 1000000 + "1") is None


def test_the_log_tail_of_a_run_without_a_report_is_shown_without_control_characters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, first, last = history(
        tmp_path / "repo",
        {
            "calc/__init__.py": FIXED,
            "tests/test_n.py": ADD + "def test_n():\n    assert add(1, 2) == 3\n",
        },
    )
    arguments = ["grade", str(repo.root), "--base", first, "--head", last, "--runner", "local"]
    command = [*PYTEST, "-p", "no_such_plugin_xyz", "--color=yes"]
    main([*arguments, "--json", "--", *command])
    document = json.loads(capsys.readouterr().out)
    tail = document["runs"][0]["log_tail"]
    assert "no_such_plugin_xyz" in tail
    assert all(char == "\n" or char.isprintable() for char in tail)
    assert len(tail.splitlines()) <= 20
    main([*arguments, "--", *command])
    assert "no_such_plugin_xyz" in capsys.readouterr().out


def test_the_sandbox_environment_can_be_chosen(tmp_path: Path) -> None:
    repo, first, last = history(tmp_path / "repo", {"tests/test_n.py": "def test_n():\n    pass\n"})
    grading = grade(repo.root, first, last, PYTEST, tmp_path / "s", environment="generic@1")
    assert grading.environment == "generic@1"


def test_env_assignments_before_pytest_still_name_the_tests() -> None:
    definition = CheckDefinition(
        id="grade",
        adapter=CheckAdapter.COMMAND,
        version=1,
        environment=SHELL,
        argv=("env", "PYTHONPATH=src", "python3", "-m", "pytest", "tests"),
        timeout_seconds=30,
    )
    assert reporting(definition) == (
        "env", "PYTHONPATH=src", "python3", "-m", "pytest",
        "--continue-on-collection-errors", "-v", "tests",
    )  # fmt: skip


PARAM_BODY = "def test_p(want):\n    assert add(1, 2) == want\n"
PARAM_HEAD = ADD + "import pytest\n\n\n"


def test_a_changed_parameter_under_the_same_id_is_graded(tmp_path: Path) -> None:
    mark = "@pytest.mark.parametrize('want', [pytest.param({}, id='a')])\n"
    base = {"tests/test_p.py": PARAM_HEAD + mark.format(-1) + PARAM_BODY}
    head = {"calc/__init__.py": FIXED, "tests/test_p.py": PARAM_HEAD + mark.format(3) + PARAM_BODY}
    grading = run(tmp_path, head, base)
    assert grades(grading) == {"tests/test_p.py::test_p[a]": Grade.MEANINGFUL}


def test_a_dropped_skip_keeps_its_ids_and_is_graded(tmp_path: Path) -> None:
    mark = "@pytest.mark.parametrize('want', [3])\n"
    base = {"tests/test_p.py": PARAM_HEAD + "@pytest.mark.skip\n" + mark + PARAM_BODY}
    head = {"calc/__init__.py": FIXED, "tests/test_p.py": PARAM_HEAD + mark + PARAM_BODY}
    grading = run(tmp_path, head, base)
    assert grades(grading) == {"tests/test_p.py::test_p[3]": Grade.MEANINGFUL}


def test_a_changed_class_decorator_grades_every_id_of_its_tests(tmp_path: Path) -> None:
    mark = "@pytest.mark.parametrize('want', [pytest.param({}, id='x')])\n"
    body = "class TestG:\n    def test_m(self, want):\n        assert add(1, 2) == want\n"
    base = {"tests/test_g.py": PARAM_HEAD + mark.format(-1) + body}
    head = {"calc/__init__.py": FIXED, "tests/test_g.py": PARAM_HEAD + mark.format(3) + body}
    grading = run(tmp_path, head, base)
    assert grades(grading) == {"tests/test_g.py::TestG::test_m[x]": Grade.MEANINGFUL}


def test_an_oversized_log_still_gives_a_tail(tmp_path: Path) -> None:
    script = "head -c 9000000 /dev/zero | tr '\\0' x; echo; echo tailmarker; exit 127"
    head = {
        "calc/__init__.py": FIXED,
        "tests/test_n.py": ADD + "def test_n():\n    assert add(1, 2) == 3\n",
    }
    grading = run(tmp_path, head, None, "sh", "-c", script)
    assert grading.runs[0].classification is Kind.WRONG_REASON
    assert grading.runs[0].log_tail is not None
    assert "tailmarker" in grading.runs[0].log_tail


def test_a_test_file_under_a_git_like_component_is_reported_not_judged(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "w", datetime.now(UTC))
    changes = [
        Change(".GIT/tests/test_x.py", "100644", False),
        Change("a/../test_y.py", "100644", False),
    ]
    found = _changed(workspace, "0" * 40, changes, Language.PYTHON)
    assert [(item.path, item.grade) for item in found.findings] == [
        (".GIT/tests/test_x.py", Grade.NOT_JUDGED),
        ("a/../test_y.py", Grade.NOT_JUDGED),
    ]
    assert "not a path a tree may hold" in found.findings[0].reason


def test_choosing_an_image_for_go_says_that_test_names_are_not_read(tmp_path: Path) -> None:
    repo, first, last = history(tmp_path / "repo", {"x_test.go": "package x\n"})
    grading = grade(
        repo.root,
        first,
        last,
        ("true",),
        tmp_path / "s",
        language=Language.GO,
        environment="generic@1",
    )
    assert any("generic@1" in note and "go" in note for note in grading.notes)

"""`relay-controller grade` over small real repositories, run on this machine with real pytest."""

import json
from pathlib import Path

import pytest
from grade_support import BUGGY, FIXED, OLD_TEST, PYTEST, history
from prove_support import digest

from relay_controller.grade import GradeError, grade
from relay_controller.grade_report import Grade, Grading
from relay_controller.main import main
from relay_controller.prove_classify import Kind
from relay_controller.runners import reporting
from relay_controller.testfiles import Language, Role, role
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.environments import GO, SHELL


def graded(root: Path, scratch: Path, head: dict[str, str | None], **more: object) -> Grading:
    repo, first, last = history(root / "repo", head)
    return grade(repo.root, first, last, PYTEST, scratch, **more)  # type: ignore[arg-type]


def one(grading: Grading, test: str | None = None) -> tuple[Grade, bool]:
    (found,) = [item for item in grading.findings if item.test == test]
    return found.grade, found.weak


def test_a_test_that_fails_an_assertion_at_base_and_passes_at_head_means_something(
    tmp_path: Path,
) -> None:
    test = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": FIXED, "tests/test_add.py": test}
    )
    assert one(grading, "test_add") == (Grade.MEANINGFUL, False)
    assert [run.classification for run in grading.runs] == [Kind.FAILS, Kind.PASSES]
    assert grading.meaningful


def test_a_test_that_already_passes_at_base_proves_nothing_about_the_change(
    tmp_path: Path,
) -> None:
    test = "from calc import add\n\n\ndef test_zero():\n    assert add(0, 0) == 0\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": FIXED, "tests/test_zero.py": test}
    )
    assert one(grading, "test_zero") == (Grade.PASSES_AT_BASE, False)
    assert not grading.meaningful


def test_a_test_that_fails_at_head_cannot_be_judged(tmp_path: Path) -> None:
    test = "from calc import add\n\n\ndef test_wrong():\n    assert add(1, 2) == 4\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": FIXED, "tests/test_wrong.py": test}
    )
    assert one(grading, "test_wrong") == (Grade.FAILS_AT_HEAD, False)
    assert grading.runs[1].classification is Kind.FAILS


def test_a_test_that_cannot_import_code_that_does_not_exist_yet_is_the_weaker_signal(
    tmp_path: Path,
) -> None:
    code = FIXED + "\n\ndef mul(a, b):\n    return a * b\n"
    test = "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    grading = graded(
        tmp_path, tmp_path / "s", {"calc/__init__.py": code, "tests/test_mul.py": test}
    )
    assert one(grading, "test_mul") == (Grade.MEANINGFUL, True)
    assert grading.runs[0].classification is Kind.WRONG_REASON
    assert grading.runs[0].reason == "pytest broke before or while collecting tests"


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
    assert one(grading, "test_add") == (Grade.MEANINGFUL, False)
    assert one(grading, "test_mul") == (Grade.MEANINGFUL, True)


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
    assert one(grading, "test_fixture") == (Grade.MEANINGFUL, False)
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
    assert one(grading, "test_add") == (Grade.MEANINGFUL, False)


def test_a_deleted_test_file_is_not_judged_and_nothing_runs(tmp_path: Path) -> None:
    grading = graded(tmp_path, tmp_path / "s", {"tests/test_old.py": None})
    assert [(item.path, item.grade, item.reason) for item in grading.findings] == [
        ("tests/test_old.py", Grade.NOT_JUDGED, "deleted at head")
    ]
    assert grading.runs == []
    assert not grading.meaningful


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
    assert code == 1
    assert "no test file changed" in capsys.readouterr().out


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
    assert document["meaningful"] is True
    assert [run["where"] for run in document["runs"]] == ["base", "head"]
    assert document["tests"] == [
        {
            "path": "tests/test_add.py",
            "test": "test_add",
            "grade": "meaningful",
            "weak": False,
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

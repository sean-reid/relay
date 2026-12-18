from pathlib import Path

from relay_controller.blind_feedback import blind_checks, blind_warning
from relay_controller.held_out_names import declared_names
from relay_domain.acceptance import CheckDefinition


def check(argv: list[str], pattern: str | None = "FAILED") -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "hidden",
            "adapter": "command",
            "version": 1,
            "environment": "python@project",
            "argv": argv,
            "timeout_seconds": 30,
            "held_out": "heldout/hidden",
            "feedback_pattern": pattern,
        }
    )


def stored(tmp_path: Path, name: str, text: str) -> dict[str, dict[str, Path]]:
    path = tmp_path / name
    path.write_text(text)
    return {"hidden": {name: path}}


PYTEST = ["python", "-m", "pytest", "test_hidden.py"]


def test_a_pytest_check_with_declared_names_is_not_blind(tmp_path: Path) -> None:
    files = stored(tmp_path, "test_hidden.py", "def test_reach():\n    assert False\n")
    definition = check(PYTEST)
    assert declared_names(definition, files["hidden"]) is not None
    assert blind_checks([definition], files) == []


def test_a_pytest_check_whose_files_declare_no_test_is_blind(tmp_path: Path) -> None:
    files = stored(tmp_path, "test_hidden.py", "VALUE = 1\n")
    assert blind_checks([check(PYTEST)], files) == ["hidden"]


def test_a_command_with_no_name_reader_is_blind(tmp_path: Path) -> None:
    files = stored(tmp_path, "hidden.sh", "echo case-1: expected 2\nexit 1\n")
    assert blind_checks([check(["sh", "hidden.sh"])], files) == ["hidden"]


def test_a_check_without_a_feedback_pattern_or_held_out_files_is_never_blind(
    tmp_path: Path,
) -> None:
    files = stored(tmp_path, "hidden.sh", "exit 1\n")
    visible = check(["sh", "hidden.sh"]).model_copy(update={"held_out": None})
    assert blind_checks([check(["sh", "hidden.sh"], None), visible], files) == []


def test_the_warning_says_the_worker_only_learns_that_it_failed() -> None:
    assert "only told that it failed" in blind_warning("hidden")

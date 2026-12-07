"""run_check gives the worker declared names for a recognised runner and pattern text otherwise."""

from pathlib import Path

from check_support import definition

from relay_controller.check_result import Executed
from relay_controller.checks import run_check
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import GO, SHELL

GO_SOURCE = (
    'package p_test\n\nimport "testing"\n\n'
    "func TestAlpha(t *testing.T) {}\nfunc TestBeta(t *testing.T) {}\n"
)
LOG = "--- FAIL: TestBeta (0.00s)\n--- FAIL: Testpackage_p_test\n--- FAIL: TestAlpha (0.00s)\n"


class Writing:
    """A runner that writes a fixed log and fails, as a check whose code printed it would."""

    isolated = False

    def __init__(self, log: str) -> None:
        self.log = log

    def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
        log.write_text(self.log)
        return Executed(CheckOutcome.FAILED, 1, "exited with status 1")


def failed(
    tmp_path: Path,
    *argv: str,
    environment: str,
    source: str = GO_SOURCE,
    shows_output: bool = False,
) -> str:
    stored = tmp_path / "stored_test.go"
    stored.write_text(source)
    tree = tmp_path / "tree"
    tree.mkdir()
    found = run_check(
        definition(
            *argv,
            environment=environment,
            held_out="held",
            feedback_pattern=r"^--- FAIL: Test\w+",
            feedback_shows_output=shows_output,
        ),
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        Writing(LOG),
        {"unit": {"p/a_test.go": stored}},
    )
    assert found.outcome is CheckOutcome.FAILED
    return found.detail


def test_a_recognised_runner_gives_declared_names_and_no_text_the_process_printed(
    tmp_path: Path,
) -> None:
    detail = failed(tmp_path, "go", "test", "./p", environment=GO)
    assert detail.splitlines() == [
        "held-out check unit failed",
        "failed: TestAlpha",
        "failed: TestBeta",
        "and 1 other match not tied to a test name",
    ]
    assert "package_p_test" not in detail
    assert "--- FAIL" not in detail


def test_an_unknown_runner_gives_only_that_the_check_failed(tmp_path: Path) -> None:
    detail = failed(tmp_path, "sh", "-c", "go test ./p", environment=SHELL)
    assert detail == "held-out check unit failed"


def test_an_unknown_runner_with_the_opt_in_keeps_the_text_the_pattern_matched(
    tmp_path: Path,
) -> None:
    detail = failed(tmp_path, "sh", "-c", "go test ./p", environment=SHELL, shows_output=True)
    assert detail.splitlines() == [
        "held-out check unit failed",
        "--- FAIL: TestBeta",
        "--- FAIL: Testpackage_p_test",
        "--- FAIL: TestAlpha",
    ]


def test_a_recognised_runner_whose_files_declare_no_name_gives_only_that_the_check_failed(
    tmp_path: Path,
) -> None:
    detail = failed(tmp_path, "go", "test", "./p", environment=GO, source="package p\n")
    assert detail == "held-out check unit failed"


def test_the_opt_in_keeps_the_text_when_a_recognised_runner_declares_no_name(
    tmp_path: Path,
) -> None:
    detail = failed(
        tmp_path, "go", "test", "./p", environment=GO, source="package p\n", shows_output=True
    )
    assert "--- FAIL: Testpackage_p_test" in detail

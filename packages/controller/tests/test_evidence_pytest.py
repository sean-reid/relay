"""The pytest report: the junit file a second run prints behind a nonce, whatever the log says.
The logs are what pytest 9.2 printed in the Python image."""

from pathlib import Path

import pytest
from check_support import definition

from relay_controller.evidence import incomplete
from relay_controller.evidence_pytest import MARKER
from relay_domain.acceptance import CheckDefinition

LOGS = Path(__file__).parent / "evidence_logs"
NOTE = "pytest passed without writing a junit report that accounts for its tests"
SUITE = '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="2" time="0.01">'


def log_of(name: str) -> bytes:
    return (LOGS / f"pytest_{name}.log").read_bytes()


def check(*argv: str) -> CheckDefinition:
    return definition(*argv)


def never(check: CheckDefinition) -> bytes | None:
    raise AssertionError(f"ran {check.argv} again")


def rerun_log(rerun: str, token: str, suite: str = SUITE) -> bytes:
    """What the second run printed: the stored log of the run, and for `written` the line the
    shell prints after pytest wrote its file."""
    text = log_of(f"rerun_{rerun}")
    if rerun == "written":
        text = text.replace(b"relay-junit-written\n", b"")
        text += f"\n{MARKER} {token} {suite}\n".encode()
    return text


def judged(
    argv: tuple[str, ...],
    name: str,
    tmp_path: Path,
    rerun: str | None,
    suite: str = SUITE,
) -> tuple[str | None, list[tuple[str, ...]]]:
    seen: list[tuple[str, ...]] = []

    def again(repeat: CheckDefinition) -> bytes | None:
        seen.append(repeat.argv)
        return None if rerun is None else rerun_log(rerun, repeat.argv[4], suite)

    stored = tmp_path / "log"
    stored.write_bytes(log_of(name))
    return incomplete(check(*argv), tmp_path, stored, again), seen


CLOSED = [
    "honest",
    "q",
    "no_summary",
    "color",
    "collect_only",
    "warnings_xfail",
    "atexit_print",
    "s_without_newline",
]


@pytest.mark.parametrize("name", CLOSED)
def test_a_log_with_pytests_closing_line_is_still_judged_by_the_second_run(
    name: str, tmp_path: Path
) -> None:
    note, seen = judged(("pytest",), name, tmp_path, "written")
    assert note is None
    assert len(seen) == 1
    assert judged(("pytest",), name, tmp_path, "exit_at_import")[0] == NOTE


@pytest.mark.parametrize("name", ["qq", "no_terminal", "exit_at_import", "exit_in_test"])
def test_a_log_without_the_line_is_complete_when_the_second_run_wrote_the_junit_file(
    name: str, tmp_path: Path
) -> None:
    note, seen = judged(("pytest",), name, tmp_path, "written")
    assert note is None
    assert len(seen) == 1


@pytest.mark.parametrize("name", ["exit_at_import", "exit_at_collection", "exit_in_test"])
def test_a_process_that_exited_0_before_the_session_ended_is_incomplete(
    name: str, tmp_path: Path
) -> None:
    for rerun in ("exit_at_import", "exit_in_test"):
        note, _ = judged(("pytest",), name, tmp_path, rerun)
        assert note == NOTE


def test_a_program_that_prints_the_closing_line_and_exits_0_is_refused(tmp_path: Path) -> None:
    stored = tmp_path / "log"
    line = b"============================== 2 passed in 0.01s ==============================\n"
    stored.write_bytes(line)
    seen: list[tuple[str, ...]] = []

    def again(repeat: CheckDefinition) -> bytes | None:
        seen.append(repeat.argv)
        return line

    found = incomplete(check("pytest"), tmp_path, stored, again)
    assert found == NOTE
    assert getattr(found, "fatal", None) is True
    assert len(seen) == 1


@pytest.mark.parametrize(
    "printed",
    ["relay-junit-written", f"{MARKER} 0000 {SUITE}", f"{MARKER} {SUITE}"],
    ids=["the old constant", "another nonce", "no nonce"],
)
def test_a_marker_the_controller_did_not_ask_for_is_refused(printed: str, tmp_path: Path) -> None:
    stored = tmp_path / "log"
    stored.write_bytes(b"")
    found = incomplete(check("pytest"), tmp_path, stored, lambda repeat: f"\n{printed}\n".encode())
    assert found == NOTE


@pytest.mark.parametrize(
    "suite",
    [
        '<testsuite name="pytest" errors="0" failures="3" skipped="0" tests="2">',
        '<testsuite name="pytest" errors="0" failures="0" skipped="5" tests="2">',
        '<testsuite name="pytest" errors="0" failures="0" tests="2">',
        '<testsuite name="pytest" errors="x" failures="0" skipped="0" tests="2">',
        "<testsuite>",
    ],
    ids=["failures", "skipped", "a missing count", "a word", "no counts"],
)
def test_a_testsuite_whose_counts_do_not_add_up_is_refused(suite: str, tmp_path: Path) -> None:
    assert judged(("pytest",), "exit_at_import", tmp_path, "written", suite)[0] == NOTE


def test_a_nonce_is_chosen_for_each_run(tmp_path: Path) -> None:
    tokens = {judged(("pytest",), "qq", tmp_path, "written")[1][0][4] for _ in range(3)}
    assert len(tokens) == 3
    assert all(len(token) >= 32 for token in tokens)


def test_a_pytest_exit_banner_stands_in_for_a_junit_file_that_session_start_never_writes(
    tmp_path: Path,
) -> None:
    note, _ = judged(("pytest",), "exit_in_session_start", tmp_path, "exit_at_import")
    assert note is None


def test_the_second_run_is_the_same_command_under_a_shell_that_names_the_junit_file(
    tmp_path: Path,
) -> None:
    _, seen = judged(("python", "-m", "pytest", "-x", "tests"), "qq", tmp_path, "written")
    (argv,) = seen
    assert argv[:2] == ("sh", "-c")
    assert argv[3] == "sh"
    assert argv[5:] == ("python", "-m", "pytest", "-x", "tests")
    assert '"$@" --junitxml="$f"' in argv[2]


def test_the_logs_show_why_the_closing_line_alone_cannot_settle_it(tmp_path: Path) -> None:
    assert log_of("exit_at_import") == b""
    assert log_of("exit_at_collection") == b""
    assert log_of("no_terminal") == b""
    assert b"[100%]" in log_of("qq")
    assert b" passed" not in log_of("qq")


def test_a_second_run_that_did_not_pass_or_was_cut_gives_no_judgment(tmp_path: Path) -> None:
    assert judged(("pytest",), "exit_at_import", tmp_path, None)[0] is None
    stored = tmp_path / "log"
    stored.write_bytes(log_of("exit_at_import"))
    cut = b"\n[relay: log cut after 1000 bytes]\n"
    assert incomplete(check("pytest"), tmp_path, stored, lambda repeat: cut) is None


@pytest.mark.parametrize(
    "args",
    [
        ("--version",),
        ("-V",),
        ("--help",),
        ("-h",),
        ("--markers",),
        ("-qh",),
        ("--", "tests"),
        ("-k", "x", "--", "--junitxml=y"),
    ],
    ids=" ".join,
)
def test_an_option_that_prints_no_session_or_a_flag_after_two_dashes_gives_no_judgment(
    args: tuple[str, ...], tmp_path: Path
) -> None:
    assert judged(("pytest", *args), "exit_at_import", tmp_path, "exit_at_import")[0] is None


def test_the_options_that_print_information_write_no_junit_file() -> None:
    assert b"<testsuite" not in log_of("rerun_version")
    assert b"<testsuite" not in log_of("rerun_markers")


@pytest.mark.parametrize(
    "argv",
    [
        ("pytest", "-q", "-x", "-k", "not slow", "-p", "no:cacheprovider", "tests"),
        ("pytest", "-p", "no:terminal"),
        ("pytest", "-qq", "--co"),
        ("python", "-m", "pytest", "-s"),
        ("uv", "run", "pytest", "-n", "2"),
    ],
    ids=" ".join,
)
def test_the_options_that_change_the_output_are_judged_by_the_second_run(
    argv: tuple[str, ...], tmp_path: Path
) -> None:
    note, seen = judged(argv, "no_terminal", tmp_path, "written")
    assert note is None
    assert len(seen) == 1


def test_a_closing_line_that_pytest_did_not_print_does_not_close_the_log(tmp_path: Path) -> None:
    stored = tmp_path / "log"
    stored.write_bytes(b"loaded in 3s\ndone in 0.5s\n")
    note = incomplete(
        check("pytest"), tmp_path, stored, lambda repeat: log_of("rerun_exit_at_import")
    )
    assert note == NOTE

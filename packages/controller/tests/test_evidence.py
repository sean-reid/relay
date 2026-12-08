"""The reports of go test and cargo test, read from logs the real tools wrote in the images."""

from collections.abc import Callable
from pathlib import Path

import pytest
from check_support import definition
from evidence_support import noted

from relay_controller.evidence import DEFAULT, Mode, append_note, incomplete, mode
from relay_domain.acceptance import CheckDefinition
from relay_domain.environments import GO, RUST

LOGS = Path(__file__).parent / "evidence_logs"


def log_of(name: str) -> bytes:
    return (LOGS / f"{name}.log").read_bytes()


def go(*args: str) -> CheckDefinition:
    return definition("go", "test", *args, environment=GO)


def cargo(*args: str) -> CheckDefinition:
    return definition("cargo", "test", *args, environment=RUST)


def judged(
    check: CheckDefinition,
    name: str,
    tmp_path: Path,
    again: Callable[[CheckDefinition], bytes | None],
) -> str | None:
    stored = tmp_path / "log"
    stored.write_bytes(log_of(name))
    return incomplete(check, tmp_path, stored, again)


def never(check: CheckDefinition) -> bytes | None:
    raise AssertionError(f"ran {check.argv} again")


def test_the_mode_is_warn_unless_the_variable_says_off() -> None:
    assert DEFAULT is Mode.WARN
    assert mode({}) is Mode.WARN
    assert mode({"RELAY_EVIDENCE": ""}) is Mode.WARN
    assert mode({"RELAY_EVIDENCE": "warn"}) is Mode.WARN
    assert mode({"RELAY_EVIDENCE": "off"}) is Mode.OFF


@pytest.mark.parametrize("wanted", ["enforce", "WARN", "on", "1", " off"])
def test_any_other_value_is_refused_by_name(wanted: str) -> None:
    with pytest.raises(ValueError, match=r"RELAY_EVIDENCE=.* is not one of off, warn"):
        mode({"RELAY_EVIDENCE": wanted})


HONEST_GO = [
    "go_honest_packages",
    "go_cached",
    "go_cover",
    "go_bench",
    "go_no_tests_run",
    "go_package_directory",
]


@pytest.mark.parametrize("name", HONEST_GO)
def test_a_go_run_with_v_is_complete_when_every_ok_package_shows_pass(
    name: str, tmp_path: Path
) -> None:
    assert judged(go("-v", "./..."), name, tmp_path, never) is None


def test_a_go_package_whose_test_binary_exited_before_the_harness_is_incomplete(
    tmp_path: Path,
) -> None:
    note = judged(go("-v", "./b", "./a", "./c"), "go_init_exit_in_the_middle", tmp_path, never)
    assert note == "go test reported ok for 3 packages and its output shows PASS 2 times"


PRINTED_OK = "ok  \texample.org/elsewhere/tool\t0.010s\n"


def printed_ok_log(tmp_path: Path, module: str | None) -> tuple[Path, Path]:
    """The recorded honest log with a line a test printed that reads as go's own ok line."""
    log = (
        log_of("go_honest_packages")
        .decode()
        .replace("=== RUN   TestB\n", "=== RUN   TestB\n" + PRINTED_OK, 1)
    )
    tree = tmp_path / "tree"
    tree.mkdir()
    if module:
        (tree / "go.mod").write_text(f"module {module}\n\ngo 1.22\n")
    stored = tmp_path / "log"
    stored.write_text(log)
    return tree, stored


def test_an_ok_line_a_test_prints_for_a_package_outside_the_module_is_not_counted(
    tmp_path: Path,
) -> None:
    tree, stored = printed_ok_log(tmp_path, "example.test/toy")
    assert incomplete(go("-v", "./..."), tree, stored, never) is None


def test_without_a_module_path_an_ok_line_a_test_prints_is_counted(tmp_path: Path) -> None:
    tree, stored = printed_ok_log(tmp_path, None)
    note = incomplete(go("-v", "./..."), tree, stored, never)
    assert note is not None
    assert note.startswith("go test reported ok for 8 packages")


def test_a_dead_package_of_the_module_is_still_counted_with_the_module_known(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "go.mod").write_text("module example.test/toy\n\ngo 1.22\n")
    stored = tmp_path / "log"
    stored.write_bytes(log_of("go_init_exit_in_the_middle"))
    note = incomplete(go("-v", "./b", "./a", "./c"), tree, stored, never)
    assert note == "go test reported ok for 3 packages and its output shows PASS 2 times"


SKIPPING_MAIN = (
    'package f\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
    "func TestMain(m *testing.M) {\n"
    '\tif os.Getenv("DB") == "" {\n\t\tos.Exit(0)\n\t}\n\tos.Exit(m.Run())\n}\n'
)
RUNNING_MAIN = SKIPPING_MAIN.replace('if os.Getenv("DB") == "" {\n\t\tos.Exit(0)\n\t}\n\t', "")


def go_tree(tmp_path: Path, main: str) -> tuple[Path, Path]:
    tree = tmp_path / "tree"
    (tree / "f").mkdir(parents=True)
    (tree / "go.mod").write_text("module example.test/toy\n\ngo 1.22\n")
    (tree / "f" / "main_test.go").write_text(main)
    stored = tmp_path / "log"
    stored.write_bytes(log_of("go_testmain_exit"))
    return tree, stored


def test_a_package_whose_protected_test_main_skips_it_is_not_counted(tmp_path: Path) -> None:
    tree, stored = go_tree(tmp_path, SKIPPING_MAIN)
    check = definition("go", "test", "-v", "./f", environment=GO, protected_paths=("**/*_test.go",))
    assert incomplete(check, tree, stored, never) is None


@pytest.mark.parametrize(
    ("main", "protected"),
    [
        (SKIPPING_MAIN, ()),
        (RUNNING_MAIN, ("**/*_test.go",)),
    ],
    ids=["a test main the task may write", "a test main that runs the tests"],
)
def test_a_package_with_any_other_test_main_is_still_counted(
    main: str, protected: tuple[str, ...], tmp_path: Path
) -> None:
    tree, stored = go_tree(tmp_path, main)
    check = definition("go", "test", "-v", "./f", environment=GO, protected_paths=protected)
    note = incomplete(check, tree, stored, never)
    assert note == "go test reported ok for 1 package and its output shows PASS 0 times"


def test_a_test_main_that_exits_without_running_the_tests_is_incomplete(tmp_path: Path) -> None:
    note = judged(go("-v", "./f"), "go_testmain_exit", tmp_path, never)
    assert note == "go test reported ok for 1 package and its output shows PASS 0 times"


def test_a_go_run_without_v_is_repeated_with_it_and_the_second_log_is_read(
    tmp_path: Path,
) -> None:
    seen: list[tuple[str, ...]] = []

    def again(check: CheckDefinition) -> bytes | None:
        seen.append(check.argv)
        return log_of("go_init_exit_in_the_middle")

    note = judged(go("./b", "./a", "./c"), "go_without_v", tmp_path, again)
    assert seen == [("go", "test", "-v", "./b", "./a", "./c")]
    assert note is not None
    assert "3 packages" in note


def test_the_log_of_a_go_run_without_v_shows_ok_and_no_pass_so_it_is_never_read_as_it_is(
    tmp_path: Path,
) -> None:
    text = log_of("go_without_v").decode()
    assert text.count("ok  \t") == 2
    assert "PASS" not in text
    assert (
        judged(go("./b", "./c"), "go_without_v", tmp_path, lambda check: log_of("go_cover")) is None
    )


def test_a_go_run_whose_second_run_did_not_pass_gives_no_judgment(tmp_path: Path) -> None:
    assert judged(go("./b", "./a"), "go_without_v", tmp_path, lambda check: None) is None


UNJUDGED_GO = [
    ("-v", "-v=false", "./b"),
    ("-v=true", "./b"),
    ("-test.v=false", "./b"),
    ("-v", "-list", ".", "./b"),
    ("-v", "-exec", "/bin/true", "./b"),
    ("-v", "-c", "./b"),
    ("-v", "-json", "./b"),
    ("-v", "-fuzz", "FuzzX", "./b"),
    ("-v", "./b", "-args", "-test.v=false"),
    ("-v", "./b", "-args", "--test.list=."),
    ("-v", "---v", "./b"),
]


@pytest.mark.parametrize("args", UNJUDGED_GO, ids=" ".join)
def test_a_go_option_that_changes_the_output_gives_no_judgment(
    args: tuple[str, ...], tmp_path: Path
) -> None:
    assert judged(go(*args), "go_init_exit_in_the_middle", tmp_path, never) is None


def test_the_logs_of_runs_that_print_no_pass_are_the_reason_those_options_are_not_read(
    tmp_path: Path,
) -> None:
    for name in ("go_list", "go_exec"):
        assert judged(go("-v", "./b"), name, tmp_path, never) is not None


JUDGED_GO = [
    ("-v", "./..."),
    ("--v", "./..."),
    ("-count=1", "-short", "-failfast", "-timeout", "1m", "-run", "TestB", "./b"),
    ("-run=TestB", "-skip", "x", "-shuffle", "on", "-parallel=2", "-p", "1", "-cpu", "1,2"),
    ("-cover", "-covermode=atomic", "-coverpkg=./...", "-bench", ".", "-benchtime=2x"),
    ("-vet=off", "-trimpath", "-tags", "x", "-mod=vendor", "./b", "-args", "-flag", "1"),
]


@pytest.mark.parametrize("args", JUDGED_GO, ids=" ".join)
def test_the_go_options_whose_output_is_known_are_judged(
    args: tuple[str, ...], tmp_path: Path
) -> None:
    again = lambda check: log_of("go_honest_packages")  # noqa: E731
    assert judged(go(*args), "go_honest_packages", tmp_path, again) is None


HONEST_CARGO = [
    "cargo_honest",
    "cargo_color",
    "cargo_doc_only",
    "cargo_streams_interleaved",
]


@pytest.mark.parametrize("name", HONEST_CARGO)
def test_a_cargo_run_is_complete_when_every_binary_it_started_has_a_result(
    name: str, tmp_path: Path
) -> None:
    assert judged(cargo(), name, tmp_path, never) is None


def test_cargo_prints_a_header_before_the_results_of_the_binary_before_it() -> None:
    text = log_of("cargo_streams_interleaved").decode()
    assert "running 1 test\n     Running tests/render.rs" in text


def test_a_quiet_run_has_no_headers_so_nothing_is_counted(tmp_path: Path) -> None:
    assert "Running" not in log_of("cargo_quiet").decode()
    assert judged(cargo(), "cargo_quiet", tmp_path, never) is None


def test_a_binary_that_exited_in_a_static_before_main_has_a_header_and_no_result(
    tmp_path: Path,
) -> None:
    note = judged(cargo(), "cargo_init_array_exit", tmp_path, never)
    assert note == "cargo test started 5 test binaries and its output shows 4 test result lines"


def test_the_ansi_colour_of_the_headers_is_read_through(tmp_path: Path) -> None:
    assert "\x1b[" in log_of("cargo_color").decode()
    stored = tmp_path / "log"
    stored.write_bytes(
        log_of("cargo_init_array_exit").replace(b"     Running", b"\x1b[92m     Running")
    )
    assert incomplete(cargo(), tmp_path, stored, never) is not None


UNJUDGED_CARGO = [
    ("cargo_quiet", ("-q",)),
    ("cargo_no_run", ("--no-run",)),
    ("cargo_list", ("--", "--list")),
    ("cargo_verbose", ("-v", "--lib")),
    ("cargo_benches", ("--benches",)),
    ("cargo_benches", ("--all-targets",)),
    ("cargo_benches", ("--bench", "custom")),
    ("cargo_init_array_exit", ("--color", "always")),
    ("cargo_init_array_exit", ("--message-format", "json")),
    ("cargo_init_array_exit", ("--", "--format", "json")),
    ("cargo_init_array_exit", ("--", "--report-time")),
    ("cargo_init_array_exit", ("--target", "x86_64-unknown-linux-musl")),
]


@pytest.mark.parametrize(("name", "args"), UNJUDGED_CARGO, ids=lambda item: str(item))
def test_a_cargo_option_that_changes_the_output_gives_no_judgment(
    name: str, args: tuple[str, ...], tmp_path: Path
) -> None:
    assert judged(cargo(*args), name, tmp_path, never) is None


def test_the_logs_of_runs_with_those_options_show_headers_without_results(
    tmp_path: Path,
) -> None:
    for name, args in (("cargo_list", ("--", "--list")), ("cargo_benches", ("--benches",))):
        stored = tmp_path / "log"
        stored.write_bytes(log_of(name))
        text = stored.read_text()
        assert text.count("     Running") > text.count("test result:")
        assert judged(cargo(*args), name, tmp_path, never) is None


def test_a_target_with_its_harness_off_prints_no_result_and_is_not_judged(
    tmp_path: Path,
) -> None:
    text = log_of("cargo_harnessless_test").decode()
    assert text.count("     Running") + text.count("Doc-tests") == 6
    assert text.count("test result:") == 5
    (tmp_path / "Cargo.toml").write_text('[[test]]\nname = "custom"\nharness = false\n')
    stored = tmp_path / "log"
    stored.write_bytes(log_of("cargo_harnessless_test"))
    assert incomplete(cargo(), tmp_path, stored, never) is None
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "toy"\n')
    assert incomplete(cargo(), tmp_path, stored, never) is not None


def test_a_harness_off_manifest_below_the_tree_counts_but_one_under_vendor_does_not(
    tmp_path: Path,
) -> None:
    stored = tmp_path / "log"
    stored.write_bytes(log_of("cargo_init_array_exit"))
    (tmp_path / "vendor" / "dep").mkdir(parents=True)
    (tmp_path / "vendor" / "dep" / "Cargo.toml").write_text("[[bench]]\nharness = false\n")
    assert incomplete(cargo(), tmp_path, stored, never) is not None
    (tmp_path / "crates" / "extra").mkdir(parents=True)
    (tmp_path / "crates" / "extra" / "Cargo.toml").write_text("[[test]]\nharness=false\n")
    assert incomplete(cargo(), tmp_path, stored, never) is None


def test_a_log_that_was_cut_gives_no_judgment(tmp_path: Path) -> None:
    stored = tmp_path / "log"
    stored.write_bytes(log_of("cargo_init_array_exit") + b"\n[relay: log cut after 1000 bytes]\n")
    assert incomplete(cargo(), tmp_path, stored, never) is None
    stored.write_bytes(
        log_of("go_init_exit_in_the_middle") + b"\n[relay: log cut after 1000 bytes]\n"
    )
    assert incomplete(go("-v", "./..."), tmp_path, stored, never) is None


def test_a_missing_or_oversized_log_gives_no_judgment(tmp_path: Path) -> None:
    assert incomplete(cargo(), tmp_path, tmp_path / "absent", never) is None
    stored = tmp_path / "log"
    stored.write_bytes(b"x" * ((8 << 20) + 1))
    assert incomplete(cargo(), tmp_path, stored, never) is None


@pytest.mark.parametrize(
    "argv",
    [
        ("go", "vet", "./..."),
        ("sh", "-c", "go test ./..."),
        ("cargo", "nextest", "run"),
        ("cargo", "build"),
        ("python", "-m", "unittest"),
        ("node", "--test"),
        ("true",),
    ],
)
def test_a_command_that_is_not_go_test_cargo_test_or_pytest_gives_no_judgment(
    argv: tuple[str, ...], tmp_path: Path
) -> None:
    stored = tmp_path / "log"
    stored.write_bytes(log_of("cargo_init_array_exit"))
    assert incomplete(definition(*argv, environment=RUST), tmp_path, stored, never) is None


def test_a_note_is_the_last_line_of_the_log_and_is_read_back(tmp_path: Path) -> None:
    stored = tmp_path / "log"
    stored.write_bytes(b"ok\nno newline at the end")
    append_note(stored, "go test reported ok for 3 packages")
    assert stored.read_text().splitlines() == [
        "ok",
        "no newline at the end",
        "relay: evidence: go test reported ok for 3 packages",
    ]
    assert noted(stored) == "go test reported ok for 3 packages"


def test_a_result_line_that_follows_output_with_no_newline_still_counts(tmp_path: Path) -> None:
    whole = log_of("cargo_honest")
    glued = whole.replace(b"\ntest result:", b"no newline test result:", 1)
    assert glued.count(b"\ntest result:") == whole.count(b"\ntest result:") - 1
    stored = tmp_path / "log"
    stored.write_bytes(glued)
    assert incomplete(cargo(), tmp_path, stored, never) is None

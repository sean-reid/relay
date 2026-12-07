from relay_controller.expected_files import ExpectedTest
from relay_controller.ran_tests import caution, unseen
from relay_controller.runners import Runner

GO_LOG = b"""=== RUN   TestTotal
--- PASS: TestTotal (0.00s)
=== RUN   TestShout
=== RUN   TestShout/sub
--- PASS: TestShout (0.00s)
    --- PASS: TestShout/sub (0.00s)
PASS
ok  \texample.test/toy\t0.004s
=== RUN   TestLines
--- FAIL: TestLines (0.00s)
FAIL
FAIL\texample.test/toy/cmd/shout\t0.003s
FAIL\texample.test/toy/broken [build failed]
?   \texample.test/toy/empty\t[no test files]
"""

CARGO_LOG = b"""   Compiling toy v0.1.0
     Running unittests src/lib.rs (target/debug/deps/toy-1)

running 1 test
test tests::total_adds ... ok

     Running tests/render.rs (target/debug/deps/render-2)

running 3 tests
test renders_signed ... ok
test inner::deep ... FAILED
test should_fail - should panic ... ok

   Doc-tests toy

running 1 test
test src/lib.rs - total (line 1) ... ok
"""

PYTEST_LOG = b"""tests/test_one.py::test_a PASSED                                         [ 25%]
tests/test_one.py::test_b[1-2] FAILED                                    [ 50%]
tests/test_one.py::TestK::test_m SKIPPED (reason)                        [ 75%]
tests/test_one.py::TestK::test_n XFAIL                                   [100%]
FAILED tests/test_one.py::test_b[1-2] - assert False
=== 1 failed, 1 passed, 1 skipped, 1 xfailed in 0.05s ===
"""

PASS, CROSS, DOWN, CARET = (chr(code) for code in (0x2713, 0xD7, 0x2193, 0x276F))
VITEST_LOG = (
    f"\n {PASS} test/lib.test.ts > lib > adds 1ms\n"
    f" {CROSS} test/lib.test.ts > lib > uppercases 2ms\n"
    f" {DOWN} test/parse.test.ts > skipped one [skipped]\n"
    " FAIL  test/lib.test.ts > lib > uppercases\n"
).encode()


def listed(group: str, *names: str) -> list[ExpectedTest]:
    return [ExpectedTest(group, name) for name in names]


def test_go_names_come_from_the_run_lines_of_each_package() -> None:
    expected = [
        *listed("example.test/toy", "TestTotal", "TestShout", "TestLost"),
        *listed("example.test/toy/cmd/shout", "TestLines", "TestGone"),
        *listed("example.test/toy/broken", "TestBroken"),
        *listed("example.test/toy/empty", "TestEmpty"),
    ]
    assert unseen(Runner.GO, expected, GO_LOG) == [
        ExpectedTest("example.test/toy", "TestLost"),
        ExpectedTest("example.test/toy/cmd/shout", "TestGone"),
    ]


def test_a_go_run_without_verbose_output_names_nothing() -> None:
    log = b"--- FAIL: TestLines (0.00s)\nFAIL\nFAIL\texample.test/toy\t0.003s\n"
    assert unseen(Runner.GO, listed("example.test/toy", "TestLines", "TestOther"), log) == []


def test_cargo_names_come_from_the_lines_of_each_test_binary() -> None:
    expected = listed("tests/render.rs", "renders_signed", "inner::deep", "should_fail", "lost")
    assert unseen(Runner.CARGO, expected, CARGO_LOG) == listed("tests/render.rs", "lost")


def test_cargo_ignores_unit_and_doc_test_binaries() -> None:
    assert unseen(Runner.CARGO, listed("tests/other.rs", "x"), CARGO_LOG) == []


def test_pytest_names_come_from_a_verbose_run_without_the_parameters() -> None:
    expected = [
        *listed("tests/test_one.py", "test_a", "test_b", "TestK::test_m", "TestK::test_n", "lost"),
        *listed("tests/test_two.py", "test_c"),
    ]
    assert unseen(Runner.PYTEST, expected, PYTEST_LOG) == listed("tests/test_one.py", "lost")


def test_a_pytest_run_that_only_lists_failures_names_nothing() -> None:
    log = b"..F.\nFAILED tests/test_one.py::test_b - assert False\n1 failed, 3 passed\n"
    assert unseen(Runner.PYTEST, listed("tests/test_one.py", "test_a", "test_b"), log) == []


def test_vitest_names_come_from_a_verbose_run() -> None:
    expected = [
        *listed("test/lib.test.ts", "lib > adds", "lib > uppercases", "lib > lost"),
        *listed("test/parse.test.ts", "skipped one", "never ran"),
        *listed("test/absent.test.ts", "x"),
    ]
    assert unseen(Runner.VITEST, expected, VITEST_LOG) == [
        ExpectedTest("test/lib.test.ts", "lib > lost"),
        ExpectedTest("test/parse.test.ts", "never ran"),
    ]


def test_a_vitest_default_run_names_nothing_per_file() -> None:
    log = (
        f" {PASS} test/parse.test.ts (1 test) 2ms\n"
        f" {CARET} test/lib.test.ts (2 tests | 1 failed) 3ms\n"
        f"   {CROSS} lib > uppercases 2ms\n"
        " FAIL  test/lib.test.ts > lib > uppercases\n"
    ).encode()
    assert unseen(Runner.VITEST, listed("test/lib.test.ts", "lib > adds"), log) == []


def test_a_log_that_shows_no_run_names_nothing_for_any_runner() -> None:
    for runner in (Runner.GO, Runner.CARGO, Runner.PYTEST, Runner.VITEST):
        assert unseen(runner, listed("x", "a"), b"error: could not compile\n") == []
    assert unseen(Runner.NODE_TEST, listed("x", "a"), PYTEST_LOG) == []


def test_the_caution_names_three_and_counts_the_rest() -> None:
    missing = listed("tests/render.rs", "a", "b", "c", "d", "e")
    text = caution(Runner.CARGO, missing, 9)
    assert text is not None
    assert text.startswith("5 of 9 listed tests show no result in the run")
    assert "same test binary" in text
    assert "a in tests/render.rs, b in tests/render.rs, c in tests/render.rs and 2 more" in text
    assert caution(Runner.CARGO, [], 9) is None


def test_a_vitest_title_that_ends_like_a_duration_is_kept_whole_and_cut() -> None:
    expected = listed("test/a.test.ts", "waits 5s", "plain")
    with_time = f" {PASS} test/a.test.ts > waits 5s 2ms\n {PASS} test/a.test.ts > plain 1ms\n"
    without = f" {PASS} test/a.test.ts > waits 5s\n {PASS} test/a.test.ts > plain\n"
    assert unseen(Runner.VITEST, expected, with_time.encode()) == []
    assert unseen(Runner.VITEST, expected, without.encode()) == []
    gone = f" {PASS} test/a.test.ts > plain 1ms\n".encode()
    assert unseen(Runner.VITEST, expected, gone) == listed("test/a.test.ts", "waits 5s")


def test_pytest_output_that_hides_result_lines_gives_no_names() -> None:
    log = (
        b"tests/test_one.py::test_a printed text\n"
        b"PASSED\n"
        b"tests/test_one.py::test_b PASSED\n"
        b"=== 2 passed in 0.01s ===\n"
    )
    assert (
        unseen(Runner.PYTEST, listed("tests/test_one.py", "test_a", "test_b", "test_c"), log) == []
    )


def test_pytest_without_a_closing_line_gives_no_names() -> None:
    log = b"tests/test_one.py::test_a PASSED\n"
    assert unseen(Runner.PYTEST, listed("tests/test_one.py", "test_a", "test_c"), log) == []


def test_pytest_that_stopped_after_the_first_failure_names_the_rest() -> None:
    log = b"tests/test_one.py::test_a FAILED   [ 50%]\n=== 1 failed in 0.01s ===\n"
    assert unseen(Runner.PYTEST, listed("tests/test_one.py", "test_a", "test_b"), log) == listed(
        "tests/test_one.py", "test_b"
    )


CARGO_QUIET = b"""     Running tests/render.rs (target/debug/deps/render-2)

running 3 tests
test a ... test b ... printed text
ok
ok
test c ... ok

test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
"""


def test_cargo_output_from_threads_that_runs_into_the_result_lines_gives_no_names() -> None:
    assert unseen(Runner.CARGO, listed("tests/render.rs", "a", "b", "c", "d"), CARGO_QUIET) == []


def test_cargo_names_must_add_up_to_the_result_line() -> None:
    log = (
        b"     Running tests/render.rs (x)\n\nrunning 3 tests\ntest a ... ok\ntest b ... ok\n\n"
        b"test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
    )
    assert unseen(Runner.CARGO, listed("tests/render.rs", "a", "b", "z"), log) == []


def test_cargo_names_in_a_binary_that_died_before_its_result_line_are_read() -> None:
    log = b"     Running tests/render.rs (x)\n\nrunning 3 tests\ntest a ... ok\n"
    assert unseen(Runner.CARGO, listed("tests/render.rs", "a", "b"), log) == listed(
        "tests/render.rs", "b"
    )


def test_go_output_that_runs_into_a_run_line_gives_no_names() -> None:
    log = b"printed without a newline=== RUN   TestA\n=== RUN   TestB\nPASS\nok  \tx/y\t0.1s\n"
    assert unseen(Runner.GO, listed("x/y", "TestA", "TestB", "TestC"), log) == []

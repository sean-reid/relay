"""What prove makes of vitest and node --test checks, from the output the real tools wrote in the
node@26 sandbox, with no Docker. In the samples @X, @A, @C, @M and @I stand for the cross, arrow,
tick, times and info marks the runners print."""

import time

import pytest
from node_runner_samples import SAMPLES

from relay_controller.check_result import Executed
from relay_controller.held_out import try_matches
from relay_controller.prove_classify import Kind, classify
from relay_controller.runners import is_js_test_run
from relay_domain.acceptance import CheckDefinition, CheckOutcome

NODE = "node@26"
FAILED = Executed(CheckOutcome.FAILED, 1, "exited with status 1")
DID_NOT_RUN = "the runner did not get as far as running a test"
VITEST_PATTERN = r"FAIL  \S+ > .+"
CROSS, ARROW, TICK, TIMES, INFO = (chr(code) for code in (0x2716, 0x276F, 0x2713, 0xD7, 0x2139))
NODE_PATTERN = rf"^{CROSS} (?!\S+\.[cm]?[jt]sx? \().+?(?= \([0-9.]+m?s\)$)"


def real(text: str) -> bytes:
    marks = {"@X": CROSS, "@A": ARROW, "@C": TICK, "@M": TIMES, "@I": INFO}
    for stand_in, mark in marks.items():
        text = text.replace(stand_in, mark)
    return text.encode()


VITEST_ASSERTION = real("""
 RUN  v5.1.2 /work

 @A test/held/holdout.test.ts (3 tests | 3 failed) 16ms
   @M total of nothing is zero 11ms
   @M total counts negatives 1ms
   @M shout of nothing is a bang 3ms

⎯⎯⎯⎯⎯⎯⎯ Failed Tests 3 ⎯⎯⎯⎯⎯⎯⎯

 FAIL  test/held/holdout.test.ts > total of nothing is zero
AssertionError: expected 1 to be +0 // Object.is equality

 FAIL  test/held/holdout.test.ts > total counts negatives
AssertionError: expected 3 to be -3 // Object.is equality

 FAIL  test/held/holdout.test.ts > shout of nothing is a bang
AssertionError: expected '' to be '!' // Object.is equality

 Test Files  1 failed (1)
      Tests  3 failed (3)
   Start at  01:59:23
   Duration  696ms (import 76%, transform 18%, tests 4%, worker 1%)
""")
VITEST_MISSING_EXPORT = real("""
 RUN  v5.1.2 /work

 @A test/held/holdout.test.ts (3 tests | 2 failed) 19ms
   @C total of nothing is zero 3ms
   @M total counts negatives 12ms
   @M shout of nothing is a bang 1ms

 FAIL  test/held/holdout.test.ts > shout of nothing is a bang
TypeError: shout is not a function

 Test Files  1 failed (1)
      Tests  2 failed | 1 passed (3)
""")
VITEST_NO_FILES = b"""
 RUN  v5.1.2 /work

No test files found, exiting with code 1
filter: test/nothing
include: test/**/*.test.ts
exclude:  **/node_modules/**, **/.git/**
"""
VITEST_SYNTAX_ERROR = real("""
 RUN  v5.1.2 /work

 @A test/held/holdout.test.ts (0 test)

⎯⎯⎯⎯⎯⎯ Failed Suites 1 ⎯⎯⎯⎯⎯⎯⎯

 FAIL  test/held/holdout.test.ts [ test/held/holdout.test.ts ]
Error: Transform failed with 2 errors:

[PARSE_ERROR] Expected function name
   ╭─[ src/lib.ts:1:17 ]
 1 │ export function (

 Test Files  1 failed (1)
      Tests  no tests
   Start at  01:59:28
""")
VITEST_MISSING_PACKAGE = real("""
 RUN  v5.1.2 /work

 @A test/held/holdout.test.ts (0 test)

 FAIL  test/held/holdout.test.ts [ test/held/holdout.test.ts ]
Error: Cannot find package 'nope-pkg' imported from /work/src/lib.ts

 Test Files  1 failed (1)
      Tests  no tests
""")
VITEST_NOT_INSTALLED = b"""npm error code ENOTCACHED
npm error request to https://registry.npmjs.org/vitest failed: cache mode is 'only-if-cached' but no cached response is available.
npm error A complete log of this run can be found in: /tmp/npm-cache/_logs/2026-12-06T01_59_34_147Z-debug-0.log
"""
NODE_ASSERTION = real("""@X total of nothing is zero (1.3845ms)
@X total counts negatives (0.210833ms)
@X shout of nothing is a bang (0.226458ms)
@I tests 3
@I suites 0
@I pass 0
@I fail 3

@X failing tests:

test at test/held/holdout.node.ts:5:1
@X total of nothing is zero (1.3845ms)
  AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:
""")
NODE_FILE_FAILED = real("""node:internal/modules/esm/resolve:989
    throw error;
    ^

Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'nope-pkg' imported from /work/src/lib.ts
Node.js v26.14.0
@X test/held/holdout.node.ts (135.790334ms)
@I tests 1
@I suites 0
@I pass 0
@I fail 1

@X failing tests:

test at test/held/holdout.node.ts:1:1
@X test/held/holdout.node.ts (135.790334ms)
  'test failed'
""")
NODE_SYNTAX_ERROR = real("""file:///work/src/lib.ts:1
export function (
                ^

SyntaxError [ERR_INVALID_TYPESCRIPT_SYNTAX]: Expected ident
@X test/held/holdout.node.ts (102.427167ms)
@I tests 1
@I fail 1
""")
NODE_NOT_FOUND = b"Could not find 'test/held/none.ts'\n"
TSC_ERROR = b"src/lib.ts(16,14): error TS2322: Type 'string' is not assignable to type 'number'.\n"
NPM_TEST_ASSERTION = (
    b"> toy@1.0.0 test\n> vitest run\n" + VITEST_ASSERTION + b"npm error Lifecycle script"
)


def definition(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": argv,
            "timeout_seconds": 600,
        }
        | fields
    )


VITEST = definition(
    "npx", "vitest", "run", "test/held", held_out="held", feedback_pattern=VITEST_PATTERN
)
NODE_TEST = definition(
    "node", "--test", "test/held/holdout.node.ts", held_out="held", feedback_pattern=NODE_PATTERN
)
UNIT_VITEST = definition("npx", "vitest", "run", id="unit")
UNIT_NODE = definition("node", "--test", "test/", id="unit")
NO_PACKAGE = "npm could not find a package to run"
NO_MATCH = "exit status 1, 0 distinct pattern matches"
CASES = [
    (
        "held-vitest-assertion",
        VITEST,
        VITEST_ASSERTION,
        Kind.FAILS,
        "exit status 1, 3 distinct pattern matches",
    ),
    (
        "held-vitest-missing-export",
        VITEST,
        VITEST_MISSING_EXPORT,
        Kind.FAILS,
        "exit status 1, 1 distinct pattern match",
    ),
    ("held-vitest-no-files", VITEST, VITEST_NO_FILES, Kind.WRONG_REASON, NO_MATCH),
    ("held-vitest-syntax", VITEST, VITEST_SYNTAX_ERROR, Kind.WRONG_REASON, NO_MATCH),
    ("held-vitest-missing-package", VITEST, VITEST_MISSING_PACKAGE, Kind.WRONG_REASON, NO_MATCH),
    ("held-vitest-not-installed", VITEST, VITEST_NOT_INSTALLED, Kind.WRONG_REASON, "exit status 1"),
    (
        "held-node-assertion",
        NODE_TEST,
        NODE_ASSERTION,
        Kind.FAILS,
        "exit status 1, 3 distinct pattern matches",
    ),
    ("held-node-file-failed", NODE_TEST, NODE_FILE_FAILED, Kind.WRONG_REASON, NO_MATCH),
    ("held-node-syntax", NODE_TEST, NODE_SYNTAX_ERROR, Kind.WRONG_REASON, NO_MATCH),
    ("held-node-not-found", NODE_TEST, NODE_NOT_FOUND, Kind.WRONG_REASON, NO_MATCH),
    ("unit-vitest-assertion", UNIT_VITEST, VITEST_ASSERTION, Kind.FAILS, "exited with status 1"),
    (
        "unit-vitest-missing-export",
        UNIT_VITEST,
        VITEST_MISSING_EXPORT,
        Kind.FAILS,
        "exited with status 1",
    ),
    ("unit-vitest-no-files", UNIT_VITEST, VITEST_NO_FILES, Kind.WRONG_REASON, DID_NOT_RUN),
    ("unit-vitest-syntax", UNIT_VITEST, VITEST_SYNTAX_ERROR, Kind.WRONG_REASON, DID_NOT_RUN),
    (
        "unit-vitest-missing-package",
        UNIT_VITEST,
        VITEST_MISSING_PACKAGE,
        Kind.WRONG_REASON,
        DID_NOT_RUN,
    ),
    (
        "unit-vitest-not-installed",
        UNIT_VITEST,
        VITEST_NOT_INSTALLED,
        Kind.WRONG_REASON,
        NO_PACKAGE,
    ),
    ("unit-node-assertion", UNIT_NODE, NODE_ASSERTION, Kind.FAILS, "exited with status 1"),
    ("unit-node-file-failed", UNIT_NODE, NODE_FILE_FAILED, Kind.WRONG_REASON, DID_NOT_RUN),
    ("unit-node-syntax", UNIT_NODE, NODE_SYNTAX_ERROR, Kind.WRONG_REASON, DID_NOT_RUN),
    ("unit-node-not-found", UNIT_NODE, NODE_NOT_FOUND, Kind.WRONG_REASON, DID_NOT_RUN),
]


@pytest.mark.parametrize(
    ("check", "output", "kind", "reason"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_a_runner_that_fails_before_running_a_test_is_not_a_failing_check(
    check: CheckDefinition, output: bytes, kind: Kind, reason: str
) -> None:
    verdict = classify(check, FAILED, "", output)
    assert (verdict.kind, verdict.status, verdict.reason) == (kind, 1, reason)
    assert verdict.caution is None


def test_the_feedback_patterns_show_the_names_of_failing_tests_and_no_path_or_time() -> None:
    assert try_matches(VITEST_PATTERN, VITEST_ASSERTION) == (
        [
            "FAIL  test/held/holdout.test.ts > total of nothing is zero",
            "FAIL  test/held/holdout.test.ts > total counts negatives",
            "FAIL  test/held/holdout.test.ts > shout of nothing is a bang",
        ],
        0,
    )
    assert try_matches(NODE_PATTERN, NODE_ASSERTION) == (
        [
            f"{CROSS} total of nothing is zero",
            f"{CROSS} total counts negatives",
            f"{CROSS} shout of nothing is a bang",
        ],
        0,
    )
    assert try_matches(NODE_PATTERN, NODE_FILE_FAILED) == ([], 0)
    assert try_matches(VITEST_PATTERN, VITEST_SYNTAX_ERROR) == ([], 0)


@pytest.mark.parametrize(
    "argv",
    [
        ("npm", "test"),
        ("npm", "run", "test:unit"),
        ("sh", "-c", "npm test --silent"),
        ("sh", "-c", "tsc --noEmit && npx vitest run"),
        ("env", "CI=1", "node", "--test", "test/"),
    ],
)
def test_a_check_that_runs_the_tests_through_npm_or_a_shell_reads_the_runner_the_same_way(
    argv: tuple[str, ...],
) -> None:
    check = definition(*argv)
    assert classify(check, FAILED, "", NPM_TEST_ASSERTION).kind is Kind.FAILS
    silent = classify(check, FAILED, "", VITEST_SYNTAX_ERROR)
    assert (silent.kind, silent.reason) == (Kind.WRONG_REASON, DID_NOT_RUN)


def test_a_type_check_in_the_node_environment_reads_like_any_other_command() -> None:
    tsc = definition("npx", "tsc", "--noEmit", id="types")
    verdict = classify(tsc, Executed(CheckOutcome.FAILED, 2, "exited with status 2"), "", TSC_ERROR)
    assert (verdict.kind, verdict.reason) == (Kind.FAILS, "exited with status 2")
    assert verdict.caution == "exit status 2 is not 1, so read the output"
    typecheck = definition("npm", "run", "typecheck", id="types")
    assert classify(typecheck, FAILED, "", TSC_ERROR).kind is Kind.FAILS


def test_a_vitest_summary_that_shows_no_failed_test_is_no_failing_check() -> None:
    unhandled = b" Test Files  1 passed (1)\n      Tests  3 passed (3)\n     Errors  1 error\n"
    verdict = classify(UNIT_VITEST, FAILED, "", unhandled)
    assert (verdict.kind, verdict.reason) == (Kind.WRONG_REASON, DID_NOT_RUN)


@pytest.mark.parametrize("environment", ["shell@project", "generic@1", "go@1.27"])
def test_outside_the_node_environment_the_same_output_is_read_as_it_was_before(
    environment: str,
) -> None:
    check = definition("npx", "vitest", "run", id="unit", environment=environment)
    syntax = classify(check, FAILED, "", VITEST_SYNTAX_ERROR)
    assert (syntax.kind, syntax.reason) == (Kind.FAILS, "exited with status 1")
    assert classify(check, FAILED, "", VITEST_MISSING_PACKAGE).kind is Kind.FAILS
    assert classify(check, FAILED, "", VITEST_NO_FILES).kind is Kind.FAILS


def test_a_pytest_check_in_the_node_environment_is_still_pytests() -> None:
    check = definition("pytest", "-q", id="unit")
    output = b"FAILED test_a.py::test_b - assert 1 == 2\n1 failed in 0.1s\n"
    verdict = classify(check, FAILED, "", output)
    assert (verdict.kind, verdict.caution) == (Kind.FAILS, None)


NOT_FOUND = b"npm error code E404\nnpm error 404 Not Found - GET https://registry.npmjs.org/tsx\n"
NO_EXECUTABLE = b"npm error could not determine executable to run\n"
CHECKS = {
    "tsc": ("npx", "tsc", "--noEmit"),
    "eslint": ("npx", "eslint", "."),
    "script": ("npm", "run", "typecheck"),
    "vitest": ("npx", "vitest", "run"),
    "shell": ("sh", "-c", "npx tsc --noEmit && node --test"),
}


@pytest.mark.parametrize(
    "output", [VITEST_NOT_INSTALLED, NOT_FOUND, NO_EXECUTABLE], ids=["cached", "404", "executable"]
)
@pytest.mark.parametrize("argv", CHECKS.values(), ids=CHECKS.keys())
def test_a_node_check_whose_npm_found_nothing_to_run_is_the_wrong_reason(
    argv: tuple[str, ...], output: bytes
) -> None:
    verdict = classify(definition(*argv, id="unit"), FAILED, "", output)
    assert (verdict.kind, verdict.reason) == (Kind.WRONG_REASON, NO_PACKAGE)


def test_a_held_out_check_says_no_more_than_its_status_and_match_count() -> None:
    check = definition("npx", "tsc", held_out="held", feedback_pattern="error")
    verdict = classify(check, FAILED, "", VITEST_NOT_INSTALLED)
    assert (verdict.kind, verdict.reason) == (
        Kind.WRONG_REASON,
        "exit status 1",
    )


def test_a_type_error_in_the_node_environment_still_fails_for_the_right_reason() -> None:
    verdict = classify(definition("npx", "tsc", "--noEmit", id="types"), FAILED, "", TSC_ERROR)
    assert verdict.kind is Kind.FAILS


@pytest.mark.parametrize("environment", ["shell@project", "generic@1", "go@1.27", "rust@1.100"])
@pytest.mark.parametrize(
    "output", [VITEST_NOT_INSTALLED, NO_EXECUTABLE], ids=["cached", "executable"]
)
def test_outside_the_node_environment_npm_output_is_read_as_it_was_before(
    environment: str, output: bytes
) -> None:
    check = definition("npx", "tsc", "--noEmit", id="types", environment=environment)
    verdict = classify(check, FAILED, "", output)
    assert (verdict.kind, verdict.reason) in {
        (Kind.FAILS, "exited with status 1"),
        (Kind.WRONG_REASON, "the build did not get as far as running a test"),
    }


MOCHA = ("npx", "mocha", "test/")
JEST = ("npx", "jest")
VITEST_DOT = ("npx", "vitest", "run", "--reporter=dot")
VITEST_JSON = ("npx", "vitest", "run", "--reporter=json", "--outputFile=/dev/stdout")
RAN = Kind.FAILS
NOT_RAN = Kind.WRONG_REASON
READINGS = [
    (MOCHA, "mocha-assert", RAN),
    (MOCHA, "mocha-missing", RAN),
    (MOCHA, "mocha-hook", RAN),
    (MOCHA, "mocha-syntax", NOT_RAN),
    (MOCHA, "mocha-pkg", NOT_RAN),
    (MOCHA, "mocha-nofiles", NOT_RAN),
    (MOCHA, "mocha-unhandled", NOT_RAN),
    (("npx", "mocha", "--reporter", "dot"), "mocha-dot-assert", RAN),
    (("npx", "mocha", "--reporter", "dot"), "mocha-dot-hook", RAN),
    (("npx", "mocha", "--reporter", "dot"), "mocha-dot-syntax", NOT_RAN),
    (("npx", "mocha", "--reporter", "dot"), "mocha-dot-unhandled", NOT_RAN),
    (("npx", "mocha", "--reporter", "json"), "mocha-json-assert", RAN),
    (("npx", "mocha", "--reporter", "json"), "mocha-json-hook", RAN),
    (("npx", "mocha", "--reporter", "json"), "mocha-json-syntax", NOT_RAN),
    (("npx", "mocha", "--reporter", "json"), "mocha-json-unhandled", NOT_RAN),
    (JEST, "jest-assert", RAN),
    (JEST, "jest-missing", RAN),
    (JEST, "jest-hook", RAN),
    (JEST, "jest-syntax", NOT_RAN),
    (JEST, "jest-pkg", NOT_RAN),
    (JEST, "jest-nofiles", NOT_RAN),
    (JEST, "jest-unhandled", NOT_RAN),
    (("npx", "jest", "--json"), "jest-json-assert", RAN),
    (("npx", "jest", "--json"), "jest-json-hook", RAN),
    (("npx", "jest", "--json"), "jest-json-syntax", NOT_RAN),
    (("npx", "jest", "--json"), "jest-json-unhandled", NOT_RAN),
    (UNIT_VITEST.argv, "vitest-default-hook", RAN),
    (UNIT_VITEST.argv, "vitest-default-unhandled", NOT_RAN),
    (VITEST_DOT, "vitest-dot-assert", RAN),
    (VITEST_DOT, "vitest-dot-missing", RAN),
    (VITEST_DOT, "vitest-dot-hook", RAN),
    (VITEST_DOT, "vitest-dot-syntax", NOT_RAN),
    (VITEST_DOT, "vitest-dot-pkg", NOT_RAN),
    (VITEST_DOT, "vitest-dot-nofiles", NOT_RAN),
    (VITEST_DOT, "vitest-dot-unhandled", NOT_RAN),
    (VITEST_JSON, "vitest-json-assert", RAN),
    (VITEST_JSON, "vitest-json-missing", RAN),
    (VITEST_JSON, "vitest-json-hook", RAN),
    (VITEST_JSON, "vitest-json-syntax", NOT_RAN),
    (VITEST_JSON, "vitest-json-pkg", NOT_RAN),
    (VITEST_JSON, "vitest-json-nofiles", NOT_RAN),
    (VITEST_JSON, "vitest-json-unhandled", NOT_RAN),
]


def status_of(sample: str) -> int:
    return 7 if sample.startswith("mocha") and sample.endswith("unhandled") else 1


@pytest.mark.parametrize(
    ("argv", "sample", "kind"), READINGS, ids=[reading[1] for reading in READINGS]
)
def test_what_mocha_jest_and_vitest_print_is_read_for_a_failing_test_or_none_at_all(
    argv: tuple[str, ...], sample: str, kind: Kind
) -> None:
    ran = Executed(CheckOutcome.FAILED, status_of(sample), "exited")
    verdict = classify(definition(*argv, id="unit"), ran, "", SAMPLES[sample])
    assert verdict.kind is kind
    if kind is NOT_RAN:
        assert (verdict.reason, verdict.unrun) == (DID_NOT_RUN, True)


@pytest.mark.parametrize("environment", ["shell@project", "generic@1", "go@1.27"])
@pytest.mark.parametrize("sample", ["mocha-syntax", "jest-syntax", "mocha-unhandled"])
def test_outside_the_node_environment_mocha_and_jest_output_is_read_as_it_was_before(
    environment: str, sample: str
) -> None:
    check = definition("npx", "mocha", id="unit", environment=environment)
    ran = Executed(CheckOutcome.FAILED, status_of(sample), "exited")
    assert classify(check, ran, "", SAMPLES[sample]).kind is Kind.FAILS


@pytest.mark.parametrize("argv", [MOCHA, JEST, ("mocha",), ("jest", "--ci"), ("npm", "test")])
def test_mocha_and_jest_are_test_runs_in_the_node_environment(argv: tuple[str, ...]) -> None:
    assert is_js_test_run(definition(*argv))
    assert not is_js_test_run(definition(*argv, environment="shell@project"))


def test_a_held_out_mocha_check_says_no_more_than_its_status_and_match_count() -> None:
    held = {"held_out": "held", "feedback_pattern": r"^\s+\d+\) .+"}
    check = definition(*MOCHA, **held)
    seen = classify(check, FAILED, "", SAMPLES["mocha-assert"])
    assert (seen.kind, seen.reason) == (Kind.FAILS, "exit status 1, 4 distinct pattern matches")
    syntax = classify(check, FAILED, "", SAMPLES["mocha-syntax"])
    assert (syntax.kind, syntax.reason) == (
        Kind.WRONG_REASON,
        "exit status 1, 0 distinct pattern matches",
    )
    loud = definition(*MOCHA, held_out="held", feedback_pattern="Error")
    unread = classify(loud, FAILED, "", SAMPLES["mocha-syntax"])
    assert (unread.kind, unread.unrun) == (Kind.WRONG_REASON, True)
    assert unread.reason.startswith("exit status 1, ")


def test_a_log_of_blank_lines_is_read_in_linear_time() -> None:
    started = time.process_time()
    verdict = classify(UNIT_VITEST, FAILED, "", b"\n" * 300_000)
    assert verdict.reason == DID_NOT_RUN
    assert time.process_time() - started < 5

import re

import pytest
from lean_support import ALL, candidate

from relay_controller.check_result import Executed, Fault, limit_line
from relay_controller.lean_steps import (
    ADVICE,
    EXIT_EXPORT_TOO_LARGE,
    MAX_EXPORT_BYTES,
    MAX_EXPORT_CONSTANTS,
    MAX_EXPORT_RECORDS,
    STANDARD_AXIOMS,
    Ended,
    Step,
    clip_messages,
    parse_verdict,
    results,
    shared_steps,
)
from relay_domain.acceptance import CheckOutcome

PASSED = Step(Ended.PASSED, 0)
GOOD = "export=ok\nkind=ok\nstatement=ok\ndeclarations=ok\naxioms=ok\nkernel=ok\n"


def outcomes(**changes: str) -> dict[str, tuple[CheckOutcome, str]]:
    lines = dict(line.split("=") for line in GOOD.split()) | changes
    verdict = parse_verdict("\n".join(f"{k}={v}" for k, v in lines.items()))
    found = results(ALL, PASSED, b"", True, PASSED, verdict)
    return {check_id: (found[check_id].outcome, found[check_id].detail) for check_id in found}


def test_four_declared_checks_share_one_build_and_one_verify() -> None:
    steps = shared_steps(ALL)
    assert steps is not None
    assert (steps.build_seconds, steps.verify_seconds) == (100, 400)
    assert steps.allowed_axioms == ("propext",)
    assert (steps.proof_file, steps.environment) == ("Proofs/A.lean", "lean@4.36.0")


def test_without_a_build_check_the_challenge_sets_the_build_time() -> None:
    steps = shared_steps([ALL[1]])
    assert steps is not None
    assert (steps.build_seconds, steps.verify_seconds) == (200, 200)
    assert steps.allowed_axioms == STANDARD_AXIOMS


def test_no_challenge_means_no_steps() -> None:
    assert shared_steps([ALL[0], ALL[2]]) is None


def test_every_property_ok_passes_all_four() -> None:
    assert {o for o, _ in outcomes().values()} == {CheckOutcome.PASSED}


@pytest.mark.parametrize(
    ("change", "failing", "line"),
    [
        ({"statement": "changed"}, "lean-challenge", "statement: changed"),
        ({"kind": "not_a_theorem"}, "lean-challenge", "kind: not a theorem"),
        (
            {"declarations": "changed"},
            "lean-challenge",
            "declarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
        ),
        ({"axioms": "sorryAx"}, "lean-axioms", "axioms: sorryAx"),
        ({"axioms": "sorryAx,other"}, "lean-axioms", "axioms: sorryAx, other"),
        ({"kernel": "rejected"}, "lean-recheck", "kernel: rejected"),
    ],
)
def test_each_failed_property_fails_only_its_own_check_with_a_fixed_line(
    change: dict[str, str], failing: str, line: str
) -> None:
    found = outcomes(**change)
    assert found[failing] == (CheckOutcome.FAILED, line)
    assert [k for k, (o, _) in found.items() if o is not CheckOutcome.PASSED] == [failing]


@pytest.mark.parametrize(
    ("reason", "line"),
    [
        ("malformed", "export: malformed"),
        ("too_large", f"export: too large, the limit is {MAX_EXPORT_BYTES >> 20} MiB\n{ADVICE}"),
        (
            "too_many_records",
            f"export: too large, the limit is {MAX_EXPORT_RECORDS} records\n{ADVICE}",
        ),
        (
            "too_many_constants",
            f"export: too large, the limit is {MAX_EXPORT_CONSTANTS} constants\n{ADVICE}",
        ),
        ("line_too_long", f"export: too large, the limit is 4 MiB for one line\n{ADVICE}"),
    ],
)
def test_an_unreadable_export_fails_the_challenge_and_leaves_the_checker_unrun(
    reason: str, line: str
) -> None:
    verdict = parse_verdict(f"export={reason}\n")
    found = results(ALL, PASSED, b"", True, PASSED, verdict)
    assert found["lean-challenge"] == Executed(CheckOutcome.FAILED, 0, line)
    assert found["lean-axioms"][0] is CheckOutcome.NOT_RUN
    assert found["lean-recheck"][0] is CheckOutcome.NOT_RUN


@pytest.mark.parametrize(
    "text",
    [
        "",
        GOOD + "kernel=ok\n",
        GOOD.replace("statement=ok", "statement=whatever"),
        GOOD.replace("axioms=ok", "axioms=myAxiom"),
        GOOD.replace("kernel=ok", "kernel=ok\nextra=ok"),
        GOOD.replace("kernel=ok\n", ""),
        GOOD.replace("kind=ok", "kind=not_allowed"),
        GOOD.replace("export=ok", "export=fine"),
        "export=malformed\nkind=ok\n",
        "kind=ok\n",
        GOOD.replace("statement=ok\n", "imports=ok\nstatement=ok\n"),
    ],
)
def test_a_verdict_is_read_only_when_it_is_exactly_the_known_lines(text: str) -> None:
    assert parse_verdict(text) is None


def test_a_failed_build_fails_the_build_check_and_leaves_the_rest_not_run() -> None:
    build = Step(Ended.FAILED, 1)
    found = results(ALL, build, b"A.lean:3:2: error: unknown tactic\n", False, None, None)
    assert found["lean-build"][0] is CheckOutcome.FAILED
    assert "unknown tactic" in found["lean-build"][2]
    assert {found[i][0] for i in ("lean-challenge", "lean-axioms", "lean-recheck")} == {
        CheckOutcome.NOT_RUN
    }


def test_a_build_that_compiled_but_left_no_export_fails_the_challenge_alone() -> None:
    found = results(ALL, Step(Ended.PASSED, 5), b"", False, None, None)
    assert found["lean-build"][0] is CheckOutcome.PASSED
    assert found["lean-challenge"] == Executed(CheckOutcome.FAILED, 5, "export: failed")
    assert found["lean-axioms"][0] is CheckOutcome.NOT_RUN


def test_a_build_whose_export_reached_the_size_limit_says_so_and_still_fails_the_challenge() -> (
    None
):
    build = Step(Ended.PASSED, EXIT_EXPORT_TOO_LARGE)
    found = results(ALL, build, b"", False, None, None)
    detail = f"export: too large, the limit is {MAX_EXPORT_BYTES >> 20} MiB"
    assert found["lean-challenge"].outcome is CheckOutcome.FAILED
    assert found["lean-challenge"].detail.splitlines()[0] == detail
    assert "lighter lemmas" in found["lean-challenge"].detail
    assert found["lean-build"][0] is CheckOutcome.PASSED
    assert found["lean-axioms"][0] is CheckOutcome.NOT_RUN


def test_a_build_that_ran_out_of_time_reports_a_timeout_for_the_caller_to_blame() -> None:
    build = Step(Ended.TIMED_OUT, None, limit_line(100), seconds=100)
    found = results(ALL, build, b"partial output", False, None, None)
    assert found["lean-build"] == Executed(
        CheckOutcome.INCONCLUSIVE, None, limit_line(100), Fault.TIMED_OUT, seconds=100
    )


def test_a_build_killed_by_a_signal_in_the_candidates_phase_reports_the_signal() -> None:
    build = Step(Ended.SIGNALLED, 137, "killed by signal 9", 9)
    found = results(ALL, build, b"", False, None, None)
    assert found["lean-build"] == Executed(
        CheckOutcome.INCONCLUSIVE, 137, "killed by signal 9", Fault.SIGNALLED, 9
    )


def test_a_build_killed_by_the_memory_limit_shows_no_compiler_text() -> None:
    build = Step(Ended.OUT_OF_MEMORY, 137, "killed by the memory limit")
    found = results(ALL, build, b"secret-looking text", False, None, None)
    assert found["lean-build"] == Executed(CheckOutcome.FAILED, 137, "killed by the memory limit")


def test_a_proof_file_that_is_too_large_says_so_and_is_not_called_missing() -> None:
    build = Step(Ended.FAILED, None, "the proof file is too large")
    found = results(ALL, build, b"", False, None, None)
    assert found["lean-build"] == Executed(CheckOutcome.FAILED, None, "the proof file is too large")


def test_a_verify_step_that_timed_out_reports_a_timeout_for_the_three_it_serves() -> None:
    verify = Step(Ended.TIMED_OUT, None, limit_line(400), seconds=400)
    found = results(ALL, PASSED, b"", True, verify, None)
    assert found["lean-build"][0] is CheckOutcome.PASSED
    for check in ("lean-challenge", "lean-axioms", "lean-recheck"):
        assert found[check] == Executed(
            CheckOutcome.INCONCLUSIVE, None, limit_line(400), Fault.TIMED_OUT, seconds=400
        )


def test_a_verify_step_that_ran_out_of_memory_fails_like_the_python_path_does() -> None:
    verify = Step(Ended.OUT_OF_MEMORY, 137, "killed by the memory limit")
    found = results(ALL, PASSED, b"", True, verify, None)
    assert found["lean-recheck"] == Executed(CheckOutcome.FAILED, 137, "killed by the memory limit")


def test_a_verify_step_that_exits_cleanly_with_no_readable_verdict_is_an_image_fault() -> None:
    found = results(ALL, PASSED, b"", True, Step(Ended.PASSED, 0), None)
    for check in ("lean-challenge", "lean-axioms", "lean-recheck"):
        assert found[check] == Executed(
            CheckOutcome.ENVIRONMENT_ERROR, 0, "the verifier left no readable result"
        )


def test_the_drivers_timing_lines_are_not_shown_to_the_worker() -> None:
    log = (
        b"relay-time compile-trusted 2.8s peak 560MiB python 9MiB size 0\nA.lean:1:0: error: bad\n"
    )
    shown = clip_messages(log)
    assert shown == "A.lean:1:0: error: bad"
    build = Step(Ended.FAILED, 20)
    assert "relay-time" not in results(ALL, build, log, False, None, None)["lean-build"][2]


def test_a_build_that_passed_with_a_status_other_than_zero_records_that_status() -> None:
    found = results(ALL, Step(Ended.PASSED, 5), b"", False, None, None)
    assert found["lean-build"] == Executed(CheckOutcome.PASSED, 5, "")


def test_proofs_are_grouped_by_their_proof_file_in_the_order_they_appear() -> None:
    from lean_support import lean

    from relay_controller.lean_steps import groups

    first = [lean("lean_build", 1, id="a1"), lean("lean_challenge", 1, id="a2")]
    second = [lean("lean_build", 1, id="b1", proof_file="Proofs/B.lean")]
    third = [lean("lean_axioms", 1, id="a3")]
    assert [[c.id for c in g] for g in groups([*first, *second, *third])] == [
        ["a1", "a2", "a3"],
        ["b1"],
    ]


def test_a_trusted_file_that_does_not_compile_is_an_environment_error() -> None:
    verify = Step(Ended.BROKEN, 3, "the trusted file is not usable")
    found = results(ALL, PASSED, b"", True, verify, None)
    assert found["lean-axioms"][0] is CheckOutcome.ENVIRONMENT_ERROR


def test_clipped_messages_drop_escapes_controls_and_everything_past_the_limits() -> None:
    noisy = b"\x1b[31merror\x1b[0m: bad\x07 tactic\n" + b"line\n" * 100
    shown = clip_messages(noisy)
    assert shown.startswith("error: bad tactic\n")
    assert "\x1b" not in shown
    assert "\x07" not in shown
    assert shown.count("\n") <= 41
    assert shown.endswith("...")
    assert len(clip_messages(b"x" * 10_000)) <= 2004


def test_short_messages_are_shown_whole() -> None:
    assert clip_messages(b"A.lean:1:0: error: oops\n") == "A.lean:1:0: error: oops"


def test_a_failed_build_is_recorded_on_the_first_check_of_a_group_with_no_build_check() -> None:
    group = ALL[1:]
    build = Step(Ended.TIMED_OUT, None, limit_line(100), seconds=100)
    found = results(group, build, b"", False, None, None)
    assert found["lean-challenge"] == Executed(
        CheckOutcome.INCONCLUSIVE, None, limit_line(100), Fault.TIMED_OUT, seconds=100
    )
    assert found["lean-axioms"].outcome is CheckOutcome.NOT_RUN
    compile_error = results(
        group, Step(Ended.FAILED, 20), b"A.lean:1:0: error: bad\n", False, None, None
    )
    assert compile_error["lean-challenge"].outcome is CheckOutcome.FAILED
    assert "error: bad" in compile_error["lean-challenge"].detail
    assert results(group, PASSED, b"", True, PASSED, parse_verdict(GOOD))["lean-challenge"][0] is (
        CheckOutcome.PASSED
    )


def test_a_verify_step_whose_trusted_side_failed_is_an_environment_error_for_all_three() -> None:
    verify = Step(Ended.BROKEN, 3, "the trusted file is not usable")
    found = results(ALL, PASSED, b"", True, verify, None)
    for check in ("lean-challenge", "lean-axioms", "lean-recheck"):
        assert found[check] == Executed(
            CheckOutcome.ENVIRONMENT_ERROR, 3, "the trusted file is not usable"
        )


def test_the_module_the_proof_is_compiled_as_is_shown_as_the_proof() -> None:
    raw = b"Trusted/Target.lean:3:4: error: no\n`_private.Trusted.Target.0.f`\n"
    assert clip_messages(raw) == "Cand/Proof.lean:3:4: error: no\n`_private.Cand.Proof.0.f`"


def test_the_forged_verdict_candidate_writes_a_verdict_the_controller_would_accept() -> None:
    written = re.search(r'writeFile "/relay/out/verdict.txt" "(.*)"', candidate("forged_verdict"))
    assert written is not None
    assert parse_verdict(written.group(1).replace("\\n", "\n"), True) == dict(
        line.split("=") for line in (GOOD + "theorem=even_add_even\n").split()
    )


ASKED = GOOD + "theorem=Space.t\n"


def test_a_verdict_that_was_asked_for_a_theorem_needs_the_theorem_line() -> None:
    assert parse_verdict(ASKED, True) == dict(line.split("=") for line in ASKED.split())
    assert parse_verdict(GOOD, True) is None


def test_a_theorem_line_nobody_asked_for_is_not_a_verdict() -> None:
    assert parse_verdict(ASKED) is None
    assert parse_verdict(ASKED, False) is None


@pytest.mark.parametrize("value", ["", "a b", "a=b", "a\tb"])
def test_the_theorem_line_holds_one_name_or_the_verdict_is_refused(value: str) -> None:
    assert parse_verdict(GOOD + f"theorem={value}\n", True) is None


@pytest.mark.parametrize("line", ["export=malformed", "export=too_large"])
def test_an_unreadable_export_still_carries_the_theorem_line_when_it_was_asked_for(
    line: str,
) -> None:
    assert parse_verdict(f"{line}\ntheorem=A.t\n", True) == {"export": line[7:], "theorem": "A.t"}
    assert parse_verdict(f"{line}\n", True) is None
    assert parse_verdict(f"{line}\ntheorem=A.t\n") is None
    assert parse_verdict(f"{line}\n") == {"export": line[7:]}

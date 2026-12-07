import time

import pytest

from relay_domain.lean_limits import CEILINGS, MAX_PROOF_BYTES, note, refusal

PATH = "Proofs/A.lean"
THEOREM = "theorem t : True := trivial\n"


def refused(source: str) -> str | None:
    return refusal(source, PATH)


@pytest.mark.parametrize(
    "source",
    [
        THEOREM,
        "set_option maxHeartbeats 400000 in\n" + THEOREM,
        "set_option maxHeartbeats 4000000 in\n" + THEOREM,
        "set_option maxHeartbeats 4_000_000 in\n" + THEOREM,
        "set_option synthInstance.maxHeartbeats 4000000\n" + THEOREM,
        "set_option maxRecDepth 100000\n" + THEOREM,
        "set_option synthInstance.maxSize 1000000 in\n" + THEOREM,
        "set_option synthInstance.maxSize 0 in\n" + THEOREM,
        "set_option maxHeartbeats 0x3D0900 in\n" + THEOREM,
        "set_option maxHeartbeats 0b1111010000100100000000 in\n" + THEOREM,
        "set_option maxHeartbeats 0o17204400 in\n" + THEOREM,
        "set_option maxRecDepth 0x186A0\n" + THEOREM,
        "set_option linter.unusedVariables false\n" + THEOREM,
        "set_option linter.style.longLine 100000000\n" + THEOREM,
        "set_option pp.all true in\n" + THEOREM,
        "set_option maxHeartbeatsX 0\n" + THEOREM,
        "set_option Lean.maxHeartbeats 0\n" + THEOREM,
        "set_option «maxHeartbeats.x» 0\n" + THEOREM,
        "set_option maxHeartbeats true\n" + THEOREM,
        "set_option maxHeartbeats\n" + THEOREM,
        "-- set_option maxHeartbeats 0\n" + THEOREM,
        "/- set_option maxHeartbeats 0 -/\n" + THEOREM,
        "/- a /- set_option maxHeartbeats 0 -/ set_option maxHeartbeats 0 -/\n" + THEOREM,
        'def s := "set_option maxHeartbeats 0"\n' + THEOREM,
        'def s := "a \\" set_option maxHeartbeats 0 \\" b"\n' + THEOREM,
        'def s := r#"set_option maxHeartbeats 0"#\n' + THEOREM,
        "myset_option maxHeartbeats 0\n" + THEOREM,
        "Foo.set_option maxHeartbeats 0\n" + THEOREM,
        "set_option maxHeartbeats 1e9\n" + THEOREM,
        "set_option maxHeartbeats 0x\n" + THEOREM,
        "set_option maxHeartbeats(0)\n" + THEOREM,
    ],
)
def test_a_source_that_asks_for_no_more_than_the_limits_is_not_refused(source: str) -> None:
    assert refused(source) is None


@pytest.mark.parametrize(
    ("source", "option", "value", "line"),
    [
        ("set_option maxHeartbeats 0 in\n" + THEOREM, "maxHeartbeats", "0", 1),
        ("set_option maxHeartbeats 0\n" + THEOREM, "maxHeartbeats", "0", 1),
        ("set_option maxHeartbeats 4000001 in\n" + THEOREM, "maxHeartbeats", "4000001", 1),
        ("set_option synthInstance.maxHeartbeats 0\n", "synthInstance.maxHeartbeats", "0", 1),
        (
            "set_option synthInstance.maxHeartbeats 4000001\n",
            "synthInstance.maxHeartbeats",
            None,
            1,
        ),
        ("set_option maxRecDepth 0\n", "maxRecDepth", "0", 1),
        ("set_option maxRecDepth 100001\n", "maxRecDepth", "100001", 1),
        ("set_option synthInstance.maxSize 1000001 in\n", "synthInstance.maxSize", None, 1),
        ("\n\n  set_option maxHeartbeats 0 in\n", "maxHeartbeats", "0", 3),
        ("set_option   maxHeartbeats \t 0 in\n", "maxHeartbeats", "0", 1),
        ("set_option\nmaxHeartbeats\n\n0\nin\n", "maxHeartbeats", "0", 1),
        ("set_option /- c -/ maxHeartbeats /- d -/ 0\n", "maxHeartbeats", "0", 1),
        ("set_option maxHeartbeats -- c\n  0\n", "maxHeartbeats", "0", 1),
        ("set_option maxHeartbeats 00\n", "maxHeartbeats", "00", 1),
        ("set_option maxHeartbeats 0_0\n", "maxHeartbeats", "0_0", 1),
        ("set_option maxHeartbeats 0x0\n", "maxHeartbeats", "0x0", 1),
        ("set_option maxHeartbeats 0X_0\n", "maxHeartbeats", "0X_0", 1),
        ("set_option maxHeartbeats 0b0\n", "maxHeartbeats", "0b0", 1),
        ("set_option maxHeartbeats 0o0\n", "maxHeartbeats", "0o0", 1),
        ("set_option maxHeartbeats 5_000_000\n", "maxHeartbeats", "5_000_000", 1),
        ("set_option maxHeartbeats 0x3D0901\n", "maxHeartbeats", "0x3D0901", 1),
        ("set_option maxHeartbeats 0b1111010000100100000001\n", "maxHeartbeats", None, 1),
        ("set_option maxHeartbeats 0o17204401\n", "maxHeartbeats", "0o17204401", 1),
        ("set_option maxHeartbeats 0004000001\n", "maxHeartbeats", "0004000001", 1),
        ("set_option «maxHeartbeats» 0\n", "maxHeartbeats", "0", 1),
        ("set_option «synthInstance».«maxHeartbeats» 0\n", "synthInstance.maxHeartbeats", "0", 1),
        ("set_option synthInstance.«maxSize» 2000000\n", None, None, 1),
        ("set_option maxHeartbeats 9" + "9" * 5000 + "\n", "maxHeartbeats", None, 1),
        ("/- x -/ set_option maxRecDepth 0 in\n", "maxRecDepth", "0", 1),
        ('def s := "a\nb"\nset_option maxRecDepth 0 in\n', "maxRecDepth", "0", 3),
        ("/- a\n/- b -/\nc -/\nset_option maxRecDepth 0\n", "maxRecDepth", "0", 4),
        ("theorem t : True := by\n  set_option maxHeartbeats 0 in simp\n", "maxHeartbeats", "0", 2),
        ("set_option maxHeartbeats 1 in\nset_option maxRecDepth 0 in\n", "maxRecDepth", "0", 2),
    ],
)
def test_a_source_that_removes_or_far_raises_a_limit_is_refused_with_the_line(
    source: str, option: str | None, value: str | None, line: int
) -> None:
    message = refused(source)
    assert message is not None
    assert message.startswith(f"{PATH} line {line}: set_option ")
    if option is not None:
        assert f"set_option {option} " in message
    if value is not None:
        assert f"set_option {option} {value} " in message


def test_the_message_names_the_option_the_value_and_the_limit() -> None:
    assert refused("set_option maxRecDepth 200000 in\n") == (
        f"{PATH} line 1: set_option maxRecDepth 200000 is above the limit of 100000"
    )
    assert refused("\nset_option maxHeartbeats 0 in\n") == (
        f"{PATH} line 2: set_option maxHeartbeats 0 removes the limit; "
        "the most a proof may set is 4000000"
    )


@pytest.mark.parametrize("value", ["9" * 1_000_000, "0x" + "f_" * 500_000, "0" * 1_000_000])
def test_a_huge_numeral_is_cut_in_the_message_and_the_reason_kept(value: str) -> None:
    message = refused(f"set_option synthInstance.maxHeartbeats {value} in\n")
    assert message is not None
    assert len(message) < 200
    assert message.endswith("4000000")


def test_every_ceiling_is_accepted_exactly_and_refused_one_above() -> None:
    for name, ceiling in CEILINGS.items():
        assert refused(f"set_option {name} {ceiling} in\n") is None
        assert refused(f"set_option {name} {ceiling + 1} in\n") is not None
    maximum = "".join(f"set_option {name} {value} in\n" for name, value in CEILINGS.items())
    assert refused(maximum + THEOREM) is None


def test_the_first_refused_line_is_the_one_named() -> None:
    source = "set_option maxHeartbeats 9000000\nset_option maxRecDepth 0\n"
    assert refused(source) is not None
    assert "maxHeartbeats" in str(refused(source))


def test_the_note_gives_the_numbers_the_check_uses() -> None:
    text = note()
    assert str(MAX_PROOF_BYTES) in text
    for name, ceiling in CEILINGS.items():
        assert f"{name} (" in text
        assert str(ceiling) in text


@pytest.mark.parametrize(
    "source",
    [
        "set_option «" * 100_000,
        "set_option a." * 100_000,
        "set_option " + "a." * 400_000,
        "set_option" + " " * 1_000_000 + "x",
        "set_option maxHeartbeats " + "9" * 1_000_000,
        "set_option maxHeartbeats 0x" + "f_" * 500_000,
        "/-" * 500_000,
        "set_option maxHeartbeats 0 in\n" * 30_000,
        "set_option " * 90_000 + "set_option maxHeartbeats 0 in",
    ],
)
def test_hostile_input_is_scanned_in_linear_time(source: str) -> None:
    started = time.monotonic()
    refused(source)
    assert time.monotonic() - started < 3

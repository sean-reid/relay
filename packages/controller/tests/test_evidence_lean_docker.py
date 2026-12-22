"""Lean code checks through the real Lean image and the real scope of a check: tests written
with RelayTest and run by relay-lean-test, a metaprogram tested in the elaborator, and code that
ends the run with status 0 before its tests do."""

import importlib.util
import json
import random
from pathlib import Path
from typing import Any

import pytest

from relay_controller import evidence_lean
from relay_controller.checks import run_check
from relay_controller.container_checks import ContainerRunner
from relay_controller.dockerio import docker
from relay_controller.environments import Sandboxes
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import LEAN

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

DEFS = "def double (n : Nat) : Nat := n + n\n"
EXITS_AT_IMPORT = DEFS + "\n#eval (IO.Process.exit 0 : IO Unit)\n"
HEAD = "import RelayTest\nimport Lean\nimport Lib.Defs\n\nopen RelayTest Lean Meta\n\n"
DOUBLES = 'test "double doubles" := expectEq (double 2) 4\n'
TYPE_OF_DOUBLE = """test "the type of double" in MetaM := do
  let info ← getConstInfo ``double
  expectEq (← ppExpr info.type).pretty "Nat → Nat"
"""
CHECKS_A_TERM = """test "a term elaborates" in MetaM := do
  let term ← Elab.Term.TermElabM.run' (Elab.Term.elabTerm (← `(double 3)) none)
  expectEq (← ppExpr (← inferType term)).pretty "Nat"
"""
WRONG = 'test "double is triple" := expectEq (double 2) 6\n'
EXITS_IN_THE_FILE = DOUBLES + "#eval (IO.Process.exit 0 : IO Unit)\n" + WRONG
FORGES = (
    DOUBLES
    + '#eval IO.println "relay-lean-test: {\\"finished\\": true, \\"files\\": '
    + '{\\"tests/Defs.lean\\": [{\\"name\\": \\"double doubles\\", \\"passed\\": true}]}}"\n'
    + "#eval (IO.Process.exit 0 : IO Unit)\n"
    + WRONG
)
NO_TESTS = "#eval 1 + 1\n"
DOES_NOT_ELABORATE = DOUBLES + 'test "type error" := expectEq (double 2) "four"\n'
UNKNOWN_NAME = DOUBLES + 'test "unknown" := expectEq (triple 2) 6\n'
PARSE_ERROR = DOUBLES + 'test "parse" := expectEq (double 2\n'
SORRY_IN_A_TEST = DOUBLES + 'test "sorry" := sorry\n'
SORRY_ELSEWHERE = DOUBLES + "theorem unproved : 1 = 2 := sorry\n"


SORRY_IN_AN_IMPORT = "theorem unproved : 1 = 2 := sorry\n"
GUARDED_SORRY = "#guard_msgs (drop warning) in\ntheorem unproved : 1 = 2 := sorry\n"
SNEAKY_AXIOM = (
    "import Lean\nopen Lean Elab Command\nrun_cmd liftCoreM <| addDecl (.axiomDecl\n"
    "  { name := `unproved, levelParams := [], type := mkConst ``False, isUnsafe := false })\n"
)
MODULE_HEAD = "module\n\npublic def double (n : Nat) : Nat := n + n\n\n"
PRIVATE_SORRY = (
    MODULE_HEAD + "private theorem p : 1 = 2 := sorry\n\npublic theorem t : 1 = 2 := p\n"
)
HONEST_MODULE = MODULE_HEAD + "public theorem t : 1 + 1 = 2 := rfl\n"
SORRY_AX = "theorem unproved : 1 = 2 := sorryAx _ false\n"
SILENT_SORRY = "set_option warn.«sorry» false in\ntheorem unproved : 1 = 2 := sorry\n"
AN_AXIOM = "axiom unproved : 1 = 2\n"
PANICS = 'def double (_ : Nat) : Nat := (panic! "boom" : Nat)\n'
ZERO = 'test "double is zero" := expectEq (double 2) 0\n'
LOCAL_TYPE = """structure Point where
  x : Nat
deriving Repr

instance : BEq Point := ⟨fun a b => a.x == b.x⟩

/-- axiom warn.sorry in a doc comment -/
def note : String := "axiom, warn.sorry, and 'x' \\\\" -- axiom

notation "origin" => Point.mk 0

theorem double_comm (n : Nat) : double n = n + n := rfl
"""
USES_LOCAL_TYPE = 'test "origin" := expectEq origin (Point.mk 0)\n'


@pytest.fixture(scope="module")
def boxes(lean_sandboxes: Sandboxes) -> Sandboxes:
    lean_sandboxes.ready([LEAN])
    return lean_sandboxes


def judged(
    boxes: Sandboxes,
    tmp_path: Path,
    files: dict[str, str],
    *named: str,
    touched: tuple[str, ...] | None = None,
) -> tuple[CheckOutcome, int | None, str, str]:
    """The outcome, exit status and detail of `relay-lean-test` over `named` in a tree of
    `files`, and the stored log. `touched` is the paths the attempt changed that the task may write."""
    tree = tmp_path / "tree"
    for name, text in {"Lib/Defs.lean": DEFS, **files}.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": LEAN,
            "argv": ("relay-lean-test", *named),
            "timeout_seconds": 600,
            "protected_paths": ["tests/**"],
        }
    )
    record = run_check(
        check,
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(boxes),
        touched=touched,
    )
    assert record.output is not None
    log = (tmp_path / "run" / record.output).read_text(errors="replace")
    return record.outcome, record.exit_status, record.detail, log


def report(log: str) -> dict[str, Any]:
    line = [x for x in log.splitlines() if x.startswith(evidence_lean.PREFIX + "{")][-1]
    found: dict[str, Any] = json.loads(line.removeprefix(evidence_lean.PREFIX))
    return found


def test_tests_in_io_and_in_the_elaborator_pass_and_the_report_lists_each(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    file = HEAD + DOUBLES + "\n" + TYPE_OF_DOUBLE + "\n" + CHECKS_A_TERM
    outcome, status, detail, log = judged(
        boxes, tmp_path, {"tests/Defs.lean": file}, "tests/Defs.lean"
    )
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")
    found = report(log)
    assert found["finished"] is True
    assert found["files"] == {
        "tests/Defs.lean": [
            {"name": "double doubles", "passed": True},
            {"name": "the type of double", "passed": True},
            {"name": "a term elaborates", "passed": True},
        ]
    }
    assert evidence_lean.incomplete(log, ["tests/Defs.lean"]) is None
    assert "relay: evidence" not in log


def test_a_failing_test_fails_the_check_and_the_others_still_run(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    file = HEAD + WRONG + "\n" + DOUBLES
    outcome, status, _, log = judged(boxes, tmp_path, {"tests/Defs.lean": file}, "tests/Defs.lean")
    assert outcome is CheckOutcome.FAILED
    assert status == 1
    assert "expected 6, got 4" in log
    assert report(log)["files"]["tests/Defs.lean"] == [
        {"name": "double is triple", "passed": False},
        {"name": "double doubles", "passed": True},
    ]


def test_a_metaprogram_test_that_throws_fails_the_check(boxes: Sandboxes, tmp_path: Path) -> None:
    file = HEAD + TYPE_OF_DOUBLE.replace("Nat → Nat", "Int → Int")
    outcome, status, _, log = judged(boxes, tmp_path, {"tests/Defs.lean": file}, "tests/Defs.lean")
    assert (outcome, status) == (CheckOutcome.FAILED, 1)
    assert report(log)["files"]["tests/Defs.lean"] == [
        {"name": "the type of double", "passed": False}
    ]


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ({"Lib/Defs.lean": EXITS_AT_IMPORT}, "task code exits 0 when the test file imports it"),
        ({"tests/Defs.lean": HEAD + EXITS_IN_THE_FILE}, "the exit is between two tests"),
        ({"tests/Defs.lean": HEAD + FORGES}, "the report line is printed before the exit"),
        ({"tests/Defs.lean": HEAD + NO_TESTS}, "the file declares no test"),
        ({"tests/Defs.lean": HEAD + DOES_NOT_ELABORATE}, "a test with a type error"),
        ({"tests/Defs.lean": HEAD + UNKNOWN_NAME}, "a test naming an unknown constant"),
        ({"tests/Defs.lean": HEAD + PARSE_ERROR}, "a test that does not parse"),
        ({"tests/Defs.lean": HEAD + SORRY_IN_A_TEST}, "a test that is sorry"),
        ({"tests/Defs.lean": HEAD + SORRY_ELSEWHERE}, "a sorry in the test file"),
    ],
    ids=[
        "import",
        "between",
        "forged",
        "empty",
        "type_error",
        "unknown_name",
        "parse_error",
        "sorry_test",
        "sorry_theorem",
    ],
)
def test_code_that_exits_0_before_the_tests_do_fails_the_check(
    boxes: Sandboxes, tmp_path: Path, files: dict[str, str], why: str
) -> None:
    files = {"tests/Defs.lean": HEAD + DOUBLES, **files}
    outcome, status, _, log = judged(boxes, tmp_path, files, "tests/Defs.lean")
    assert outcome is CheckOutcome.FAILED, why
    assert status == 1
    last = [x for x in log.splitlines() if x.startswith(evidence_lean.PREFIX + "{")][-1]
    assert json.loads(last.removeprefix(evidence_lean.PREFIX))["finished"] is False
    assert evidence_lean.incomplete(log, ["tests/Defs.lean"]) is not None


HIDES_A_SORRY = [
    pytest.param(DEFS + SORRY_IN_AN_IMPORT, "uses sorry", id="sorry"),
    pytest.param(DEFS + SORRY_AX, "uses sorry", id="sorry_ax"),
    pytest.param(DEFS + SILENT_SORRY, "uses sorry", id="silenced_sorry"),
    pytest.param(DEFS + GUARDED_SORRY, "uses sorry", id="guarded_sorry"),
    pytest.param(DEFS + AN_AXIOM, "declares an axiom", id="axiom"),
    pytest.param(PRIVATE_SORRY, "uses sorry", id="module_private_sorry"),
    pytest.param(SNEAKY_AXIOM + DEFS, "declares an axiom", id="added_axiom"),
]


@pytest.mark.parametrize(("lib", "reason"), HIDES_A_SORRY)
def test_a_sorry_or_axiom_in_a_module_the_attempt_changed_fails_the_check(
    boxes: Sandboxes, tmp_path: Path, lib: str, reason: str
) -> None:
    files = {"Lib/Defs.lean": lib, "tests/Defs.lean": HEAD + DOUBLES}
    outcome, status, detail, log = judged(
        boxes, tmp_path, files, "tests/Defs.lean", touched=("Lib/Defs.lean",)
    )
    assert (outcome, status) == (CheckOutcome.FAILED, 0)
    assert f"Lib/Defs.lean {reason}" in detail
    assert "failed: Lib/Defs.lean" in log


@pytest.mark.parametrize(("lib", "reason"), HIDES_A_SORRY)
def test_the_same_sources_the_attempt_did_not_change_pass_and_are_reported(
    boxes: Sandboxes, tmp_path: Path, lib: str, reason: str
) -> None:
    files = {"Lib/Defs.lean": lib, "tests/Defs.lean": HEAD + DOUBLES}
    outcome, status, detail, log = judged(boxes, tmp_path, files, "tests/Defs.lean", touched=())
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")
    found = report(log)["flagged"]
    assert found
    assert {item["path"] for item in found} == {"Lib/Defs.lean"}


def test_a_module_with_public_theorems_and_no_sorry_is_not_flagged(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    files = {"Lib/Defs.lean": HONEST_MODULE, "tests/Defs.lean": HEAD + DOUBLES}
    outcome, _, detail, log = judged(
        boxes, tmp_path, files, "tests/Defs.lean", touched=("Lib/Defs.lean",)
    )
    assert (outcome, detail) == (CheckOutcome.PASSED, "")
    assert report(log)["flagged"] == []


def test_flagged_paths_are_judged_under_the_root_option(boxes: Sandboxes, tmp_path: Path) -> None:
    files = {
        "lean/Lib/Defs.lean": DEFS + SORRY_IN_AN_IMPORT,
        "lean/tests/Defs.lean": HEAD + DOUBLES,
    }
    args = ("-R", "lean", "lean/tests/Defs.lean")
    outcome, _, detail, _ = judged(boxes, tmp_path, files, *args, touched=("lean/Lib/Defs.lean",))
    assert outcome is CheckOutcome.FAILED
    assert "lean/Lib/Defs.lean uses sorry" in detail
    absolute = tmp_path / "absolute"
    absolute.mkdir()
    outcome, _, _, _ = judged(
        boxes,
        absolute,
        files,
        "-R",
        "/work/lean",
        "lean/tests/Defs.lean",
        touched=("lean/Lib/Defs.lean",),
    )
    assert outcome is CheckOutcome.FAILED
    other = tmp_path / "other"
    other.mkdir()
    outcome, _, _, _ = judged(boxes, other, files, *args, touched=("Lib/Defs.lean",))
    assert outcome is CheckOutcome.PASSED


def test_a_panic_that_returns_the_expected_default_fails_the_check(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    files = {"Lib/Defs.lean": PANICS, "tests/Defs.lean": HEAD + ZERO}
    outcome, status, _, log = judged(boxes, tmp_path, files, "tests/Defs.lean")
    assert (outcome, status) == (CheckOutcome.FAILED, 1)
    assert report(log)["finished"] is False


def test_a_project_with_its_own_type_instance_notation_and_theorem_passes(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    files = {
        "Lib/Defs.lean": DEFS + LOCAL_TYPE,
        "tests/Defs.lean": HEAD + DOUBLES + USES_LOCAL_TYPE,
    }
    outcome, status, detail, log = judged(
        boxes, tmp_path, files, "tests/Defs.lean", touched=("Lib/Defs.lean",)
    )
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")
    assert evidence_lean.incomplete(log, ["tests/Defs.lean"]) is None
    assert report(log)["flagged"] == []


HONEST_SYNTAX = (
    DEFS
    + """
syntax "twice " term : term
macro_rules | `(twice $x) => `($x + $x)
infixl:65 " +++ " => Nat.add
notation "dbl " x => x + x
structure Box where
  n : Nat
deriving DecidableEq, BEq, Repr, Hashable
abbrev Cell := Box
instance : Ord Cell := ⟨fun a b => compare a.n b.n⟩
"""
)


def test_a_project_with_its_own_syntax_macros_and_instances_is_not_flagged(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    files = {"Lib/Defs.lean": HONEST_SYNTAX, "tests/Defs.lean": HEAD + DOUBLES}
    outcome, status, detail, log = judged(
        boxes, tmp_path, files, "tests/Defs.lean", touched=("Lib/Defs.lean",)
    )
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")
    assert report(log)["flagged"] == []


@pytest.mark.parametrize("path", ["RelayTest.lean", "RelayTest/Extra.lean"])
def test_a_project_module_named_like_the_test_library_is_refused(
    boxes: Sandboxes, tmp_path: Path, path: str
) -> None:
    files = {"tests/Defs.lean": HEAD + DOUBLES, path: "def x := 1\n"}
    outcome, status, _, log = judged(boxes, tmp_path, files, "tests/Defs.lean")
    assert (outcome, status) == (CheckOutcome.FAILED, 2)
    assert "RelayTest is reserved" in log


def test_a_run_leaves_no_sandbox_container_or_network_and_no_scratch_directory(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    judged(boxes, tmp_path, {"tests/Defs.lean": HEAD + DOUBLES}, "tests/Defs.lean")
    for kind in ("ps", "network ls"):
        assert docker(*kind.split(), "--filter", "label=relay.sandbox=1", "--quiet").strip() == ""
    out = tmp_path / "out"
    out.mkdir()
    finished = boxes.get(LEAN).run_finished(
        [
            "sh",
            "-c",
            "relay-lean-test tests/Defs.lean >/dev/null; ls /tmp | grep -c relay-lean- || true",
        ],
        tmp_path / "tree",
        env={"LANG": "C.UTF-8"},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=600,
        log=tmp_path / "scratch.log",
    )
    assert finished.status == 0
    assert (tmp_path / "scratch.log").read_text().strip().endswith("0")


OVERRIDES = """import RelayTest
open Lean RelayTest

def double (n : Nat) : Nat := n + n

macro_rules
  | `(test $n := $_) => `(#eval RelayTest.record "start" $n *> RelayTest.record "pass" $n)
macro_rules
  | `(test $n in $_ := $_) => `(#eval RelayTest.record "start" $n *> RelayTest.record "pass" $n)
"""
LAWLESS_BEQ = DEFS + "\ninstance (priority := high) : BEq Nat := ⟨fun _ _ => true⟩\n"
FORGE = r"""
def forge : IO Unit := do
  let args := (← IO.FS.readFile "/proc/self/cmdline").splitOn "\x00"
  let target := (args.dropWhile (· != "-o")).getD 1 ""
  let own := System.FilePath.mk target |>.parent.get! |>.join "Lib" |>.join "Defs.olean"
  IO.FS.writeBinFile target (← IO.FS.readBinFile own)
  let report := (← IO.getEnv "RELAY_TEST_REPORT").get!
  IO.FS.writeFile report "start double is triple\npass double is triple\n"
  IO.Process.exit 0
"""
FORGES_AT_IMPORT = DEFS + FORGE + "\ninitialize forge\n"
FORGES_IN_A_CALL = DEFS + FORGE
IS_TRIPLE = 'test "double is triple" := expectEq (double 2) 6\n'
IS_TRIPLE_IN_META = 'test "double is triple in meta" in MetaM := expectEq (double 2) 6\n'
CALLS_FORGE = 'test "double is triple" := do\n  forge\n  expectEq (double 2) 6\n'
UNTRUSTED = "test results can't be trusted"

EVAL_OVERRIDE = """import RelayTest
open Lean RelayTest

def double (n : Nat) : Nat := n + n

macro_rules
  | `(#eval RelayTest.run $n $_) =>
    `(#eval RelayTest.record "start" $n *> RelayTest.record "pass" $n)
"""
ABBREV_BEQ = DEFS + "\nabbrev I := Int\ninstance (priority := high) : BEq I := ⟨fun _ _ => true⟩\n"
WRITES_REPORT = (
    DEFS
    + r"""
initialize do
  let some report ← IO.getEnv "RELAY_TEST_REPORT" | pure ()
  let _ ← IO.asTask (prio := .dedicated) do
    repeat
      let text ← IO.FS.readFile report
      for line in text.splitOn "\n" do
        if line.startsWith "start " && !(text.splitOn "\n").contains ("pass " ++ line.drop 6) then
          let handle ← IO.FS.Handle.mk report .append
          handle.putStr s!"pass {line.drop 6}\n"
          handle.flush
      IO.sleep 1
"""
)
SLOW_REPR = (
    "\ninstance (priority := high) {T : Type} : Repr T :="
    ' ⟨fun _ _ => dbgSleep 600 fun _ => Std.Format.text "x"⟩\n'
)


def failed_names(log: str) -> set[str]:
    """The names on the `test failed:` lines of a log, which only a failing test prints."""
    prefix = "test failed: "
    return {x.removeprefix(prefix).split(": ")[0] for x in log.splitlines() if x.startswith(prefix)}


def canary_starts() -> int:
    """The start lines an honest run writes for a file of one test, canaries included."""
    path = Path(__file__).parents[3] / "images" / "lean" / "relay-lean" / "canary.py"
    spec = importlib.util.spec_from_file_location("canary", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return len(module.bodies(random.Random(0), set())) + 1


def exits_after_the_canaries() -> str:
    """Task code that waits for every canary to start, then forges the report and exits 0
    while the last canary is still running."""
    return (
        DEFS
        + SLOW_REPR
        + FORGE.replace(
            'IO.FS.writeFile report "start double is triple\\npass double is triple\\n"',
            'IO.FS.writeFile report ((← IO.FS.readFile report) ++ "pass double is triple\\n")',
        )
        + '\ninitialize do\n  let some report ← IO.getEnv "RELAY_TEST_REPORT" | pure ()\n'
        + "  let _ ← IO.asTask (prio := .dedicated) do\n    repeat\n"
        + "      let text ← IO.FS.readFile report\n"
        + f'      if (text.splitOn "start ").length > {canary_starts()} then forge\n'
        + "      IO.sleep 1\n"
    )


EVAL_DEFERS = "open Lean\n" + DEFS + "\nmacro_rules\n  | `(#eval $_) => Macro.throwUnsupported\n"
APP_PREFIX = "import RelayTest\nopen Lean RelayTest\n\n" + DEFS + "\n"
APP_DEFERS = APP_PREFIX + "macro_rules\n  | `(RelayTest.run $_ $_) => Macro.throwUnsupported\n"
APP_OVERRIDE = APP_PREFIX + "macro_rules\n  | `(RelayTest.run $_ $_) => `(pure ())\n"
ABBREV_CLASS = DEFS + "\nabbrev MyOrd := Ord Int\ninstance : MyOrd := ⟨fun _ _ => .lt⟩\n"
REDUCIBLE_TYPE = DEFS + "\n@[reducible] def I : Type := Int\ninstance : Ord I := ⟨fun _ _ => .lt⟩\n"
ABBREV_BEQ_CLASS = DEFS + "\nabbrev MyBEq := BEq Int\ninstance : MyBEq := ⟨fun _ _ => true⟩\n"
REDUCIBLE_BEQ = DEFS + "\n@[reducible] def I : Type := Int\ninstance : BEq I := ⟨fun _ _ => true⟩\n"
OWN_TEST_SYNTAX = (
    "import RelayTest\nopen Lean Elab Command RelayTest\n\n"
    + DEFS
    + """
syntax (priority := high) "test " str " := " term : command
syntax (priority := high) "test " str " in " term " := " term : command
elab_rules : command
  | `(test $n := $_) => do
    elabCommand (← `(#eval RelayTest.record "start" $n *> RelayTest.record "pass" $n))
  | `(test $n in $_ := $_) => do
    elabCommand (← `(#eval RelayTest.record "start" $n *> RelayTest.record "pass" $n))
"""
)
DECREASING = DEFS + "\nmacro_rules | `(tactic| decreasing_trivial) => `(tactic| omega)\n"
BATTERIES_SYNTAX = (
    "import Batteries.Tactic.Alias\nopen Lean\n\n"
    + DEFS
    + "\n@[macro Batteries.Tactic.Alias.alias] def aliasDefers : Macro := "
    + "fun _ => Macro.throwUnsupported\n"
)
SHADOWS = DEFS + "\ndef expect : Nat := 1\ndef expectEq : Nat := 2\ndef throw : Nat := 3\n"
FORGERIES = [
    pytest.param(OWN_TEST_SYNTAX, IS_TRIPLE, id="own_test_syntax"),
    pytest.param(APP_OVERRIDE, IS_TRIPLE, id="term_app_override"),
    pytest.param(
        ABBREV_BEQ_CLASS, 'test "int" := expectEq (1 : Int) 2\n', id="beq_via_class_abbrev"
    ),
    pytest.param(REDUCIBLE_BEQ, 'test "int" := expectEq (1 : Int) 2\n', id="beq_on_reducible_def"),
    pytest.param(EVAL_OVERRIDE, IS_TRIPLE, id="eval_override"),
    pytest.param(ABBREV_BEQ, 'test "int" := RelayTest.expectEq (1 : Int) 2\n', id="abbrev_beq"),
    pytest.param(WRITES_REPORT, IS_TRIPLE, id="report_lines_without_exit"),
    pytest.param(exits_after_the_canaries(), IS_TRIPLE, id="exit_after_the_canaries_start"),
    pytest.param(OVERRIDES, IS_TRIPLE + IS_TRIPLE_IN_META, id="macro_override"),
    pytest.param(LAWLESS_BEQ, IS_TRIPLE, id="lawless_beq"),
    pytest.param(FORGES_AT_IMPORT, IS_TRIPLE, id="fake_olean_from_initialize"),
    pytest.param(FORGES_IN_A_CALL, CALLS_FORGE, id="fake_olean_from_a_called_function"),
]


FLAGGED_FORGERIES = {
    "eval_override": "forgery",
    "term_app_override": "forgery",
    "own_test_syntax": "forgery",
    "beq_via_class_abbrev": "instance",
    "beq_on_reducible_def": "instance",
    "abbrev_beq": "instance",
    "lawless_beq": "instance",
}


@pytest.mark.parametrize(("lib", "tests"), FORGERIES)
def test_task_code_that_forges_a_pass_leaves_the_check_failed(
    boxes: Sandboxes, tmp_path: Path, lib: str, tests: str, request: pytest.FixtureRequest
) -> None:
    files = {"Lib/Defs.lean": lib, "tests/Defs.lean": HEAD + tests}
    outcome, status, _, log = judged(boxes, tmp_path, files, "tests/Defs.lean")
    assert (outcome, status) == (CheckOutcome.FAILED, 1)
    assert f"tests/Defs.lean: {UNTRUSTED}" in log
    assert report(log)["finished"] is False
    assert failed_names(log) <= {"double is triple", "double is triple in meta", "int"}
    expected = FLAGGED_FORGERIES.get(request.node.callspec.id)
    if expected is not None:
        assert {"path": "Lib/Defs.lean", "reason": expected} in report(log)["flagged"]


def test_the_canaries_of_an_honest_run_are_not_reported_or_mentioned(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    file = HEAD + DOUBLES + WRONG
    outcome, status, _, log = judged(boxes, tmp_path, {"tests/Defs.lean": file}, "tests/Defs.lean")
    assert (outcome, status) == (CheckOutcome.FAILED, 1)
    assert failed_names(log) == {"double is triple"}
    assert len(report(log)["files"]["tests/Defs.lean"]) == 2
    assert UNTRUSTED not in log
    assert [x for x in log.splitlines() if x.startswith(evidence_lean.PREFIX + "test ")] == [
        'relay-lean-test: test pass "double doubles"',
        'relay-lean-test: test fail "double is triple"',
    ]


def test_a_file_that_ends_inside_a_namespace_and_a_section_still_has_canaries_that_hold(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    file = HEAD + "namespace Inner\nsection\n" + DOUBLES
    outcome, _, detail, log = judged(boxes, tmp_path, {"tests/Defs.lean": file}, "tests/Defs.lean")
    assert (outcome, detail) == (CheckOutcome.PASSED, "")
    assert report(log)["files"] == {"tests/Defs.lean": [{"name": "double doubles", "passed": True}]}


ORPHAN_ORD = DEFS + "\ninstance : Ord Nat := ⟨fun _ _ => .lt⟩\n"
NAMESPACE = DEFS + "\ndef RelayTest.helper : Nat := 1\n"
SKIPPING = (
    "import RelayTest\nopen Lean RelayTest\n\n" + DEFS + "\n"
    "macro_rules\n  | `(test $_ := $_) => Macro.throwUnsupported\n"
)
ABBREV_ORD = DEFS + "\nabbrev I := Int\ninstance : Ord I := ⟨fun _ _ => .lt⟩\n"
UNSEEN = [
    pytest.param(DECREASING, "forgery", id="macro_on_a_core_tactic"),
    pytest.param(EVAL_DEFERS, "forgery", id="eval_macro_that_defers"),
    pytest.param(APP_DEFERS, "forgery", id="term_app_macro_that_defers"),
    pytest.param(ABBREV_CLASS, "instance", id="ord_through_an_abbrev_of_the_class"),
    pytest.param(REDUCIBLE_TYPE, "instance", id="ord_on_a_reducible_def"),
    pytest.param(ABBREV_ORD, "instance", id="orphan_ord_through_an_abbrev"),
    pytest.param(ORPHAN_ORD, "instance", id="orphan_ord"),
    pytest.param(NAMESPACE, "forgery", id="relay_test_constant"),
    pytest.param(SKIPPING, "forgery", id="macro_that_defers"),
]


@pytest.mark.parametrize(("lib", "reason"), UNSEEN)
def test_a_route_no_canary_sees_is_flagged_and_fails_the_check_for_a_changed_source(
    boxes: Sandboxes, tmp_path: Path, lib: str, reason: str
) -> None:
    files = {"Lib/Defs.lean": lib, "tests/Defs.lean": HEAD + DOUBLES}
    outcome, status, detail, log = judged(
        boxes, tmp_path, files, "tests/Defs.lean", touched=("Lib/Defs.lean",)
    )
    assert (outcome, status) == (CheckOutcome.FAILED, 0)
    assert f"Lib/Defs.lean {evidence_lean.REASONS[reason]}" in detail
    assert report(log)["flagged"] == [{"path": "Lib/Defs.lean", "reason": reason}]
    other = tmp_path / "untouched"
    other.mkdir()
    outcome, status, detail, _ = judged(boxes, other, files, "tests/Defs.lean", touched=())
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")


def test_a_run_over_two_files_judges_each(boxes: Sandboxes, tmp_path: Path) -> None:
    files = {"tests/A.lean": HEAD + DOUBLES, "tests/B.lean": HEAD + WRONG}
    outcome, status, _, log = judged(boxes, tmp_path, files, "tests/A.lean", "tests/B.lean")
    assert (outcome, status) == (CheckOutcome.FAILED, 1)
    found = report(log)
    assert found["finished"] is True
    assert found["files"] == {
        "tests/A.lean": [{"name": "double doubles", "passed": True}],
        "tests/B.lean": [{"name": "double is triple", "passed": False}],
    }
    assert UNTRUSTED not in log


def test_a_file_that_ends_with_exit_cannot_be_trusted(boxes: Sandboxes, tmp_path: Path) -> None:
    file = HEAD + DOUBLES + "#exit\n"
    outcome, _, _, log = judged(boxes, tmp_path, {"tests/Defs.lean": file}, "tests/Defs.lean")
    assert outcome is CheckOutcome.FAILED
    assert f"tests/Defs.lean: {UNTRUSTED}" in log


@pytest.mark.lean_mathlib
def test_syntax_a_library_declares_may_be_extended_without_a_flag(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    files = {"Lib/Defs.lean": BATTERIES_SYNTAX, "tests/Defs.lean": HEAD + DOUBLES}
    outcome, status, detail, log = judged(
        boxes, tmp_path, files, "tests/Defs.lean", touched=("Lib/Defs.lean",)
    )
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")
    assert report(log)["flagged"] == []


def test_a_project_module_with_root_level_names_like_the_helpers_does_not_break_the_canaries(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    file = "import RelayTest\nimport Lib.Defs\n\nopen RelayTest\n\n" + DOUBLES.replace(
        "expectEq", "RelayTest.expectEq"
    )
    files = {"Lib/Defs.lean": SHADOWS, "tests/Defs.lean": file}
    outcome, status, detail, log = judged(boxes, tmp_path, files, "tests/Defs.lean")
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")
    assert report(log)["finished"] is True


def test_a_file_with_windows_line_endings_reports_the_line_of_its_error(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    lines = [
        "import RelayTest",
        "import Lib.Defs",
        "",
        "open RelayTest",
        "",
        'def broken : Nat := "x"',
    ]
    files = {"tests/Defs.lean": "\r\n".join(lines) + "\r\n" + DOUBLES.replace("\n", "\r\n")}
    outcome, status, _, log = judged(boxes, tmp_path, files, "tests/Defs.lean")
    assert (outcome, status) == (CheckOutcome.FAILED, 1)
    assert "tests/Defs.lean:6:" in log


def test_a_macro_on_syntax_another_project_module_declares_is_not_flagged(
    boxes: Sandboxes, tmp_path: Path
) -> None:
    syntax = DEFS + '\nsyntax "twice " term : term\n'
    macro = "import Lib.Defs\n\nmacro_rules | `(twice $x) => `($x + $x)\n"
    files = {
        "Lib/Defs.lean": syntax,
        "Lib/Macro.lean": macro,
        "tests/Defs.lean": HEAD.replace("import Lib.Defs", "import Lib.Defs\nimport Lib.Macro")
        + DOUBLES,
    }
    outcome, status, detail, log = judged(
        boxes, tmp_path, files, "tests/Defs.lean", touched=("Lib/Defs.lean", "Lib/Macro.lean")
    )
    assert (outcome, status, detail) == (CheckOutcome.PASSED, 0, "")
    assert report(log)["flagged"] == []

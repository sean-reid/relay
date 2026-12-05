"""How the end of a Lean check reaches the candidate, through the path command checks use."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from check_support import definition
from lean_fake import GOOD, FakeSandbox, Script, built, check, make_tree
from lean_support import ALL

from relay_controller.check_result import signalled_line, timed_out_line
from relay_controller.verify import Verdict, candidate_programs
from relay_domain.acceptance import CheckOutcome


def test_a_lean_check_is_never_a_program_the_candidate_owns() -> None:
    task: Any = SimpleNamespace(writable_paths=("tools/**",))
    command = definition("./tools/run", id="tool", environment="shell@project")
    lean = [item.model_copy(update={"argv": ("./tools/run",)}) for item in ALL]
    assert candidate_programs(task, [command, *lean], [], {}) == {"tool"}


@pytest.mark.parametrize("status", [137, 143])
def test_a_signal_death_after_the_candidates_code_began_is_the_commands_line(
    tmp_path: Path, status: int
) -> None:
    records = check(tmp_path, make_tree(tmp_path), FakeSandbox(Script(status=status, phase=True)))
    assert records[0].outcome is CheckOutcome.FAILED
    assert records[0].detail == signalled_line("a-build", status - 128)
    assert Verdict(checks=tuple(records)).refuted


def test_a_signal_death_before_the_candidates_code_began_is_an_environment_error(
    tmp_path: Path,
) -> None:
    records = check(tmp_path, make_tree(tmp_path), FakeSandbox(Script(status=137)))
    assert records[0].outcome is CheckOutcome.ENVIRONMENT_ERROR


def test_timeouts_use_the_limit_of_the_step_that_ran_out(tmp_path: Path) -> None:
    tree = make_tree(tmp_path)
    build = check(tmp_path, tree, FakeSandbox(Script(status=None)))
    assert build[0].detail == timed_out_line("a-build", 600)
    verify = check(tmp_path, tree, FakeSandbox(built(), Script(status=None)))
    assert [r.detail for r in verify[1:]] == [
        timed_out_line(f"a-{name}", 900) for name in ("challenge", "axioms", "recheck")
    ]


def test_a_verify_step_cut_by_its_budget_passes_no_check_even_beside_a_clean_verdict(
    tmp_path: Path,
) -> None:
    tree = make_tree(tmp_path)
    cut = Script(status=4, writes={"verdict.txt": GOOD.encode()})
    records = check(tmp_path, tree, FakeSandbox(built(), cut))
    assert [r.outcome for r in records[1:]] == [CheckOutcome.FAILED] * 3
    assert [r.detail for r in records[1:]] == [
        timed_out_line(f"a-{name}", 900) for name in ("challenge", "axioms", "recheck")
    ]


def test_no_lean_check_ends_inconclusive(tmp_path: Path) -> None:
    tree = make_tree(tmp_path)
    scripts = [
        Script(status=None),
        Script(status=4),
        Script(status=137, phase=True),
        Script(status=137, oom=True),
        Script(status=3),
        Script(status=20),
        Script(status=5),
    ]
    for script in scripts:
        records = check(tmp_path, tree, FakeSandbox(script))
        assert CheckOutcome.INCONCLUSIVE not in {r.outcome for r in records}


def test_a_memory_kill_before_the_candidates_code_began_is_an_environment_error(
    tmp_path: Path,
) -> None:
    records = check(tmp_path, make_tree(tmp_path), FakeSandbox(Script(status=137, oom=True)))
    assert records[0].outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert not Verdict(checks=tuple(records)).refuted


def test_a_memory_kill_after_the_candidates_code_began_is_the_candidates(tmp_path: Path) -> None:
    script = Script(status=137, oom=True, phase=True)
    records = check(tmp_path, make_tree(tmp_path), FakeSandbox(script))
    assert (records[0].outcome, records[0].detail) == (
        CheckOutcome.FAILED,
        "killed by the memory limit",
    )

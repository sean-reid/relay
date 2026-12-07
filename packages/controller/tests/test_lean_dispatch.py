import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from check_support import sh
from lean_support import ALL

from relay_controller.check_result import Executed, Fault, unstartable_line
from relay_controller.checks import LOCAL
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_steps import Plan
from relay_domain.acceptance import CheckDefinition, CheckOutcome

COMMIT = "c" * 40
TRUSTED_TEXT = b"theorem t : True := by sorry\n"
SHA = hashlib.sha256(TRUSTED_TEXT).hexdigest()


class Recording:
    """Answers each Lean check with its own outcome and writes a log for it."""

    isolated = True

    def __init__(self) -> None:
        self.calls: list[tuple[Plan, list[str], Path, bytes]] = []

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Any = None,
    ) -> dict[str, Executed]:
        self.calls.append((plan, [d.id for d in definitions], tree, trusted.read_bytes()))
        for log in logs.values():
            log.write_text("log\n")
        return {
            d.id: Executed(CheckOutcome.FAILED, 1, "statement: changed")
            if d.id == "lean-challenge"
            else Executed(CheckOutcome.PASSED, 0, "")
            for d in definitions
        }

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        log.write_text("ran\n")
        return Executed(CheckOutcome.PASSED, 0, "")


@pytest.fixture
def held(tmp_path: Path) -> dict[str, dict[str, Path]]:
    stored = tmp_path / "stored.lean"
    stored.write_bytes(TRUSTED_TEXT)
    return {"lean-challenge": {"t/A.lean": stored}}


def pinned(sha: str) -> list[CheckDefinition]:
    return [
        item.model_copy(update={"target_sha256": sha}) if item.id == "lean-challenge" else item
        for item in ALL
    ]


def test_four_checks_make_one_call_and_keep_their_order_among_other_checks(
    tmp_path: Path, held: dict[str, dict[str, Path]]
) -> None:
    runner = Recording()
    plain = sh("true", id="unit", environment="shell@project")
    definitions = [ALL[0], plain, *pinned(SHA)[1:]]
    records = run_all_checks(definitions, tmp_path, COMMIT, tmp_path, "evidence", runner, held)
    assert [r.check_id for r in records] == ["lean-build", "unit", *[d.id for d in ALL[1:]]]
    assert len(runner.calls) == 1
    assert runner.calls[0][1] == [d.id for d in ALL if d.id != "unit"]
    assert runner.calls[0][3] == TRUSTED_TEXT
    outcomes = {r.check_id: (r.outcome, r.detail, r.held_out) for r in records}
    assert outcomes["lean-challenge"] == (CheckOutcome.FAILED, "statement: changed", False)
    assert outcomes["lean-build"] == (CheckOutcome.PASSED, "", False)
    assert all(r.output and r.output_sha256 for r in records)
    assert (tmp_path / "evidence" / "lean-axioms.log").read_text() == "log\n"


def test_a_trusted_file_that_is_not_what_the_challenge_pins_is_never_used(
    tmp_path: Path, held: dict[str, dict[str, Path]]
) -> None:
    runner = Recording()
    records = run_all_checks(pinned("0" * 64), tmp_path, COMMIT, tmp_path, "evidence", runner, held)
    assert runner.calls == []
    assert {r.outcome for r in records} == {CheckOutcome.ENVIRONMENT_ERROR}


def test_a_challenge_without_a_stored_trusted_file_is_an_environment_error(tmp_path: Path) -> None:
    runner = Recording()
    records = run_all_checks(pinned(SHA), tmp_path, COMMIT, tmp_path, "evidence", runner, {})
    assert runner.calls == []
    assert {r.outcome for r in records} == {CheckOutcome.ENVIRONMENT_ERROR}


def test_a_runner_that_cannot_verify_proofs_gives_each_check_an_environment_error(
    tmp_path: Path, held: dict[str, dict[str, Path]]
) -> None:
    records = run_all_checks(pinned(SHA), tmp_path, COMMIT, tmp_path, "evidence", LOCAL, held)
    assert [r.outcome for r in records] == [CheckOutcome.ENVIRONMENT_ERROR] * 4
    assert records[0].detail == "no local verifier for the lean_build adapter"


class Missing(Recording):
    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        log.write_text("")
        return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "not found", Fault.UNSTARTABLE)


@pytest.mark.parametrize(("owned", "outcome"), [(True, CheckOutcome.FAILED), (False, None)])
def test_command_checks_beside_lean_checks_are_blamed_by_the_programs_the_candidate_owns(
    tmp_path: Path, held: dict[str, dict[str, Path]], owned: bool, outcome: CheckOutcome | None
) -> None:
    plain = sh("true", id="unit", environment="shell@project")
    records = run_all_checks(
        [plain, *pinned(SHA)],
        tmp_path,
        COMMIT,
        tmp_path,
        "evidence",
        Missing(),
        held,
        frozenset({"unit"}) if owned else frozenset(),
    )
    unit = records[0]
    assert unit.outcome is (outcome or CheckOutcome.ENVIRONMENT_ERROR)
    assert unit.detail == (unstartable_line("unit") if owned else "not found")
    assert {r.check_id: r.outcome for r in records[1:]}["lean-challenge"] is CheckOutcome.FAILED
    assert [r.outcome for r in records[1:]].count(CheckOutcome.PASSED) == 3

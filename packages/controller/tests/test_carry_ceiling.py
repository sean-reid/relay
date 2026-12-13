"""The ceiling a handoff that carries asks its owner to approve counts the tasks that run only."""

from pathlib import Path
from typing import Any

import pytest
from carry_support import WITHOUT_GUIDE, Clock, Edit, first, work
from carry_support import backend as backend
from slice_support import metered, prepare_slice, submit_slice_to

from relay_cli.carry import CarryFrom
from relay_cli.gates import gate_problems
from relay_cli.review import build
from relay_cli.submit import read_index
from relay_store.backend import Backend
from repo_fixture import Repo


def test_the_ceiling_leaves_out_the_budgets_of_the_tasks_carried(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    directory, prepared = prepare_slice(repo, carry_from=CarryFrom(earlier, backend))

    data = build(directory, repo.root)

    assert prepared.carried == ("api", "cli")
    assert data["money"]["gross_ceiling_usd"] == "4.00"
    assert data["agreeing"]["gross_ceiling_usd"] == "4.00"


def test_the_ceiling_of_a_handoff_that_carries_nothing_is_the_whole_one(
    backend: Backend, repo: Repo
) -> None:
    directory, _ = prepare_slice(repo)
    assert build(directory, repo.root)["money"]["gross_ceiling_usd"] == "6.00"


def priced(each: str) -> Edit:
    """Three tasks of `each` dollars, with a model budget that holds them and the reserve."""

    def edit(run: dict[str, Any]) -> None:
        for task in run["tasks"]:
            task["model_budget_usd"] = f"{each}.00"
        model = 3 * int(each) + 1
        run["budget"].update(total_usd=f"{model + 1}.00", model_usd=f"{model}.00")

    return edit


def gate(directory: Path, flags: list[str]) -> list[str]:
    """What the submit gate says to the bundle with the flags a review printed."""
    approved = flags[flags.index("--approve-ceiling") + 1] if "--approve-ceiling" in flags else None
    named = flags[flags.index("--from-run") + 1] if "--from-run" in flags else None
    return gate_problems(directory, read_index(directory), approved, False, named)


@pytest.mark.parametrize(
    ("each", "carried", "needs_approval"), [("10", "12.00", False), ("30", "32.00", True)]
)
def test_the_printed_flags_pass_the_gate_and_a_bare_submit_is_judged_at_the_carried_ceiling(
    backend: Backend, repo: Repo, clock: Clock, each: str, carried: str, needs_approval: bool
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs, priced(each))
    work(backend, run_id, clock, metered(backend.evidence, WITHOUT_GUIDE))
    directory, _ = prepare_slice(repo, priced(each), carry_from=CarryFrom(run_id, backend))

    data = build(directory, repo.root)

    full = f"{3 * int(each) + 2}.00"
    assert data["money"]["gross_ceiling_usd"] == carried
    assert data["money"]["over_approval_line"] is needs_approval
    flags = data["agreeing"]["submit_flags"]
    assert ("--approve-ceiling" in flags) is needs_approval
    assert gate(directory, flags) == []
    bare = gate_problems(directory, read_index(directory), None, False)
    if needs_approval:
        assert len(bare) == 1
        assert f"the gross ceiling is ${carried}" in bare[0]
        assert full not in bare[0]
    else:
        assert bare == []
        assert int(full.split(".")[0]) > 25

from pathlib import Path

import pytest
from check_support import definition
from lean_fake import FakeSandbox, built, check, make_tree

from relay_controller.checks import LOCAL
from relay_controller.lean_checks import run_all_checks
from relay_domain.acceptance import (
    EXECUTABLE_ADAPTERS,
    LEAN_ADAPTERS,
    CheckAdapter,
    CheckOutcome,
)

needs = {CheckAdapter.SNAPSHOT: {"expected_diff": "expected.diff"}}


def runs_in_the_controller(adapter: CheckAdapter, tmp_path: Path) -> bool:
    tree = tmp_path / f"tree-{adapter.value}"
    tree.mkdir()
    (tree / "ok").write_text("x\n")
    record = run_all_checks(
        [definition("true", adapter=adapter.value, **needs.get(adapter, {}))],
        tree,
        "c" * 40,
        tmp_path / f"run-{adapter.value}",
        "evidence",
        LOCAL,
    )[0]
    return not (
        record.outcome is CheckOutcome.ENVIRONMENT_ERROR and "no local verifier" in record.detail
    )


def lean_runs_in_the_controller(tmp_path: Path) -> set[CheckAdapter]:
    records = check(tmp_path, make_tree(tmp_path), FakeSandbox(built()))
    assert [record.outcome for record in records] == [CheckOutcome.PASSED] * len(records)
    return {record.adapter for record in records}


def test_the_adapters_the_domain_lists_are_the_ones_the_controller_runs(tmp_path: Path) -> None:
    non_lean = [adapter for adapter in CheckAdapter if adapter not in LEAN_ADAPTERS]
    ran = {adapter for adapter in non_lean if runs_in_the_controller(adapter, tmp_path)}
    ran |= lean_runs_in_the_controller(tmp_path / "lean")
    assert ran == EXECUTABLE_ADAPTERS


@pytest.mark.parametrize(
    "adapter", [adapter for adapter in CheckAdapter if adapter not in EXECUTABLE_ADAPTERS]
)
def test_an_adapter_outside_the_set_is_an_environment_error_in_the_controller(
    adapter: CheckAdapter, tmp_path: Path
) -> None:
    assert not runs_in_the_controller(adapter, tmp_path)

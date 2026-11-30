"""A carry without control records reads no more than it did before control existed."""

import sys
from pathlib import Path
from typing import Any

from question_support import Ticking
from slice_support import GOOD, Submit, scripted

from bundle_fixture import seam
from relay_controller.local import carry
from relay_domain.states import RunState
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl

WATCHED = ("events", "run")


class Tapped(LocalStore):
    """The file store, noting which function asked for each events or run read."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.callers: dict[str, list[str]] = {name: [] for name in WATCHED}

    def events(self, run_id: str) -> Any:
        self.callers["events"].append(sys._getframe(1).f_code.co_name)
        return super().events(run_id)

    def run(self, run_id: str) -> Any:
        self.callers["run"].append(sys._getframe(1).f_code.co_name)
        return super().run(run_id)


def test_a_carry_without_control_reads_no_events_for_deadlines_and_no_control(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id = submit_slice()
    tapped = Tapped(store.root)
    done = carry(*seam(tapped), run_id, scripted(GOOD), Ticking())
    assert done.state is RunState.PUBLISHING
    assert "hold_spans" not in tapped.callers["events"]
    assert tapped.callers["run"].count("settle") == 1
    assert tapped.run(run_id) == done


def test_the_same_carry_with_control_does_read_the_events_for_deadlines(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id = submit_slice()
    tapped = Tapped(store.root)
    carry(*seam(tapped), run_id, scripted(GOOD), Ticking(), control=LocalControl(tapped))
    assert "hold_spans" in tapped.callers["events"]

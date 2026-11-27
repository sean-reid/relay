"""relay-controller summarise on a store holding runs with and without summaries."""

from typing import Any

import pytest
from slice_support import Clock, Submit, scripted

from bundle_fixture import file_evidence, seam
from relay_controller.local import carry
from relay_controller.main import main
from relay_domain.states import TaskState
from relay_store.local import LocalStore
from relay_store.summary import summarise


def _other(run: dict[str, Any]) -> None:
    run["project_id"] = "other-slice"


def test_the_command_writes_the_summaries_that_are_missing(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    carried = submit_slice()
    carry(*seam(store), carried, scripted(), clock)
    queued = submit_slice(manifest=_other)
    stale = store.summaries([carried])[carried].model_copy(update={"attempts": 99})
    store.save_summary(stale)
    assert store.summaries([queued]) == {}

    assert main(["summarise", "--store", str(store.root)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sorted(lines) == sorted([f"run {carried}  has a summary", f"run {queued}  summarised"])
    assert store.summaries([carried])[carried] == stale
    fresh = store.summaries([queued])[queued]
    assert fresh.tasks == dict.fromkeys(TaskState, 0)
    assert fresh == summarise(store, file_evidence(store), queued)

    assert main(["summarise", "--all", "--store", str(store.root)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sorted(lines) == sorted([f"run {carried}  summarised", f"run {queued}  summarised"])
    repaired = store.summaries([carried])[carried]
    assert repaired.attempts == 3
    assert repaired.tasks[TaskState.ACCEPTED] == 3


def test_a_run_that_cannot_be_summarised_is_reported_and_the_rest_go_on(
    store: LocalStore,
    submit_slice: Submit,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = submit_slice()
    fine = submit_slice(manifest=_other)
    real = LocalStore.save_summary

    def refuse(self: LocalStore, summary: Any) -> None:
        if summary.run_id == broken:
            raise OSError("the disk is full")
        real(self, summary)

    monkeypatch.setattr(LocalStore, "save_summary", refuse)
    assert main(["summarise", "--store", str(store.root)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert sorted(lines) == sorted(
        [f"run {broken}  not summarised (OSError)", f"run {fine}  summarised"]
    )
    assert set(store.summaries([broken, fine])) == {fine}


def test_a_run_record_that_does_not_validate_is_one_line_and_exit_one(
    store: LocalStore, submit_slice: Submit, capsys: pytest.CaptureFixture[str]
) -> None:
    damaged = submit_slice()
    (store.root / "runs" / damaged / "run.json").write_text('{"run_id": 4}')
    assert main(["summarise", "--store", str(store.root)]) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        f"the runs could not be listed: the record of run {damaged} is damaged"
    ]
    assert "Traceback" not in captured.err


def test_the_help_says_a_run_that_has_a_summary_is_left_alone_without_all(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        main(["summarise", "--help"])
    assert "without it a run that already has one is left as it is" in " ".join(
        capsys.readouterr().out.split()
    )

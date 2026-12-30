from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from control_fixture import damage_run_control, stored_text
from typer.testing import CliRunner, Result

import relay_cli.control as control_commands
from records_fixture import damage_run, damage_task, make_task, move
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.control import Wanted
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState
from relay_store import report as reports
from relay_store.backend import Backend, file_backend
from relay_store.local import LocalStore
from repo_fixture import Repo

runner = CliRunner()
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
LATER = "the controller applies it at its next step"


@pytest.fixture
def prepared(repo: Repo, handoff: Path) -> Path:
    assert prepare(handoff, repo.root).ready
    return handoff


@pytest.fixture
def backend(tmp_path: Path) -> Backend:
    return file_backend(tmp_path / "store")


def root_of(backend: Backend) -> Path:
    assert isinstance(backend.records, LocalStore)
    return backend.records.root


def cli(backend: Backend, *arguments: str, input: str | None = None) -> Result:
    return runner.invoke(app, [*arguments, "--store", str(root_of(backend))], input=input)


def queued(backend: Backend, prepared: Path, key: str = "k") -> str:
    result = runner.invoke(
        app,
        ["submit", str(prepared), "--store", str(root_of(backend)), "--idempotency-key", key],
    )
    assert result.exit_code == 0, result.output
    return str(result.output.split()[1])


def go(backend: Backend, run_id: str, *states: RunState) -> None:
    for state in states:
        move(backend.records, backend.records.run(run_id), state)


def test_a_pause_is_recorded_and_says_it_is_only_asked_for(
    backend: Backend, prepared: Path
) -> None:
    run_id = queued(backend, prepared)
    result = cli(backend, "pause", run_id[:8])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        f"pause recorded for run {run_id}",
        f"{LATER}; the attempt in progress, if any, finishes first; until then the run goes on",
    ]
    stored = backend.control.control(run_id)
    assert stored is not None
    assert (stored.wanted, stored.version, stored.requested_by.kind) == (
        Wanted.PAUSED,
        0,
        ActorKind.OWNER,
    )
    assert backend.records.run(run_id).state is RunState.QUEUED


def test_asking_again_says_so_and_changes_nothing(backend: Backend, prepared: Path) -> None:
    run_id = queued(backend, prepared)
    assert cli(backend, "pause", run_id).exit_code == 0
    before = backend.control.control(run_id)
    again = cli(backend, "pause", run_id)
    assert again.exit_code == 0
    line = again.output.strip()
    assert line.startswith(f"pause was already asked for run {run_id} 20")
    assert line.endswith(", not applied yet")
    assert backend.control.control(run_id) == before


def test_resume_and_cancel_say_what_they_recorded(backend: Backend, prepared: Path) -> None:
    run_id = queued(backend, prepared)
    assert cli(backend, "pause", run_id).exit_code == 0
    resumed = cli(backend, "resume", run_id)
    assert resumed.output.splitlines() == [
        f"resume recorded for run {run_id}",
        "the run needs no change, so the controller has nothing to apply",
    ]
    go(backend, run_id, RunState.PAUSED)
    resumed_again = cli(backend, "resume", run_id)
    assert resumed_again.exit_code == 0
    assert "already asked" in resumed_again.output
    cancelled = cli(backend, "cancel", run_id, "--yes")
    assert cancelled.output.splitlines() == [
        f"cancel recorded for run {run_id}",
        f"{LATER}; until then the run goes on",
    ]
    control = backend.control.control(run_id)
    assert control is not None
    assert control.wanted is Wanted.CANCELLED


def test_each_refusal_is_one_line_and_exit_1(backend: Backend, prepared: Path) -> None:
    waiting = queued(backend, prepared, "a")
    result = cli(backend, "resume", waiting)
    assert result.exit_code == 1
    assert result.output.strip() == control_commands.REFUSALS["not_paused"]

    cancelling = queued(backend, prepared, "b")
    assert cli(backend, "cancel", cancelling, "--yes").exit_code == 0
    for verb in ("pause", "resume"):
        refused = cli(backend, verb, cancelling)
        assert (refused.exit_code, refused.output.strip()) == (
            1,
            control_commands.REFUSALS["cancelling"],
        )

    ended = queued(backend, prepared, "c")
    go(backend, ended, RunState.RUNNING, RunState.FAILED)
    for verb in ("pause", "resume"):
        refused = cli(backend, verb, ended)
        assert (refused.exit_code, refused.output.strip()) == (
            1,
            control_commands.REFUSALS["run_finished"],
        )
    assert backend.control.control(ended) is None


def test_a_damaged_control_is_refused_and_left_as_it_was(backend: Backend, prepared: Path) -> None:
    run_id = queued(backend, prepared)
    assert cli(backend, "pause", run_id).exit_code == 0
    damage_run_control(backend.records, run_id, "{not json secret")
    refused = cli(backend, "cancel", run_id, "--yes")
    assert (refused.exit_code, refused.output.strip()) == (
        1,
        control_commands.REFUSALS["damaged_control"],
    )
    assert stored_text(backend.records, run_id) == "{not json secret"


def test_a_cancel_is_refused_while_a_task_record_cannot_be_read(
    backend: Backend, prepared: Path
) -> None:
    run_id = queued(backend, prepared)
    damage_task(backend.records, make_task(backend.records, run_id))
    refused = cli(backend, "cancel", run_id, "--yes")
    assert (refused.exit_code, refused.output.strip()) == (
        1,
        control_commands.REFUSALS["damaged_records"],
    )
    assert backend.control.control(run_id) is None


def test_an_unknown_or_ambiguous_run_exits_2(backend: Backend, prepared: Path) -> None:
    queued(backend, prepared)
    for reference in ("ffffffff", "abc"):
        result = cli(backend, "pause", reference)
        assert result.exit_code == 2
        assert "no run" in result.output


def test_cancel_without_a_terminal_and_without_yes_refuses(
    backend: Backend, prepared: Path
) -> None:
    run_id = queued(backend, prepared)
    result = cli(backend, "cancel", run_id)
    assert result.exit_code == 2
    assert "pass --yes" in result.output
    assert backend.control.control(run_id) is None


def test_cancel_on_a_terminal_asks_and_a_no_records_nothing(
    backend: Backend, prepared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_commands, "interactive", lambda: True)
    run_id = queued(backend, prepared)
    declined = cli(backend, "cancel", run_id[:8], input="n\n")
    assert declined.exit_code == 1
    assert f"ask for run {run_id} to be cancelled?" in declined.output
    assert declined.output.strip().endswith("nothing was recorded")
    assert backend.control.control(run_id) is None

    accepted = cli(backend, "cancel", run_id, input="y\n")
    assert accepted.exit_code == 0
    assert f"cancel recorded for run {run_id}" in accepted.output
    assert backend.control.control(run_id) is not None


def test_pause_and_resume_all_hold_and_release_the_store(backend: Backend) -> None:
    paused = cli(backend, "pause", "--all")
    assert paused.exit_code == 0, paused.output
    assert paused.output.splitlines() == [
        "pause recorded for the whole store",
        f"{LATER}; until then runs go on",
    ]
    assert backend.control.store_control().paused
    assert cli(backend, "pause", "--all").output.strip() == "the store was already paused"

    resumed = cli(backend, "resume", "--all")
    assert resumed.output.splitlines()[0] == "resume recorded for the whole store"
    assert not backend.control.store_control().paused
    assert cli(backend, "resume", "--all").output.strip() == "the store was already not paused"


def test_all_and_a_run_together_or_neither_is_refused(backend: Backend, prepared: Path) -> None:
    run_id = queued(backend, prepared)
    for arguments in (["pause", run_id, "--all"], ["resume"], ["pause"]):
        result = cli(backend, *arguments)
        assert result.exit_code == 2
        assert "give a run, or --all and no run" in result.output
    assert backend.control.control(run_id) is None
    assert not backend.control.store_control().paused


def test_a_resume_dated_before_the_pause_is_a_clock_refusal(backend: Backend) -> None:
    backend.control.set_store(True, OWNER, datetime.now(UTC) + timedelta(days=30))
    result = cli(backend, "resume", "--all")
    assert (result.exit_code, result.output.strip()) == (1, control_commands.REFUSALS["clock"])
    assert backend.control.store_control().paused


def test_status_is_unchanged_until_a_request_waits_then_shows_it(
    backend: Backend, prepared: Path
) -> None:
    run_id = queued(backend, prepared)
    plain = cli(backend, "status", run_id)
    data = reports.build(backend.records, backend.inputs, backend.evidence, run_id)
    short = reports.status(data, local=True, store=str(root_of(backend)))
    assert plain.output == short

    assert cli(backend, "pause", run_id).exit_code == 0
    waiting = cli(backend, "status", run_id).output
    assert waiting.startswith(short)
    extra = waiting.removeprefix(short).splitlines()
    assert len(extra) == 1
    assert extra[0].startswith("control    pause asked 20")
    assert extra[0].endswith(", not applied yet")

    go(backend, run_id, RunState.PAUSED)
    applied = cli(backend, "status", run_id).output
    assert "pause asked" not in applied


def test_status_and_runs_say_when_the_store_is_paused(backend: Backend, prepared: Path) -> None:
    run_id = queued(backend, prepared)
    before = cli(backend, "runs").output
    assert before.startswith(run_id)
    assert cli(backend, "pause", "--all").exit_code == 0

    banner, *rest = cli(backend, "runs").output.splitlines()
    assert banner.startswith("store pause asked 20")
    assert "\n".join(rest) + "\n" == before

    status = cli(backend, "status", run_id).output
    assert status.splitlines()[-1].startswith("store      pause asked 20")
    assert cli(backend, "resume", "--all").exit_code == 0
    assert cli(backend, "runs").output == before


def test_status_names_a_control_that_cannot_be_read_and_still_shows_the_run(
    backend: Backend, prepared: Path
) -> None:
    run_id = queued(backend, prepared)
    assert cli(backend, "pause", run_id).exit_code == 0
    damage_run_control(backend.records, run_id)
    data = reports.build(backend.records, backend.inputs, backend.evidence, run_id)
    result = cli(backend, "status", run_id)
    assert result.exit_code == 0
    short = reports.status(data, local=True, store=str(root_of(backend)))
    assert result.output == short + "control    stored in a form that cannot be read\n"


def test_end_of_input_at_the_cancel_confirmation_records_nothing(
    backend: Backend, prepared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_commands, "interactive", lambda: True)
    run_id = queued(backend, prepared)
    result = cli(backend, "cancel", run_id, input="")
    assert result.exit_code == 1
    assert backend.control.control(run_id) is None


def test_a_damaged_run_record_is_one_plain_line_on_a_request(
    backend: Backend, prepared: Path
) -> None:
    run_id = queued(backend, prepared)
    damage_run(backend.records, run_id, '{"run_id": "SECRET-SNIPPET"}')
    result = cli(backend, "pause", run_id)
    assert result.exit_code == 2
    assert len(result.output.strip().splitlines()) == 1
    assert "SECRET-SNIPPET" not in result.output


MONTH = Actor(kind=ActorKind.CONTROLLER, id="month-limit")
HELD = "held: the month's spending limit is reached (2026-11)"
AGAIN = "the loop holds again while the month's limit is reached"


def test_status_and_runs_name_the_months_limit_when_it_holds_the_store(
    backend: Backend, prepared: Path
) -> None:
    run_id = queued(backend, prepared)
    before = cli(backend, "runs").output
    backend.control.set_store(True, MONTH, datetime(2026, 11, 1, 3, 0, tzinfo=UTC))

    banner, *rest = cli(backend, "runs").output.splitlines()
    assert banner == f"store {HELD}"
    assert "\n".join(rest) + "\n" == before
    assert cli(backend, "status", run_id).output.splitlines()[-1] == f"store      {HELD}"


def test_another_controller_pause_still_reads_as_asked(backend: Backend) -> None:
    other = Actor(kind=ActorKind.CONTROLLER, id="something-else")
    backend.control.set_store(True, other, datetime.now(UTC))
    assert cli(backend, "runs").output.startswith("store pause asked 20")


def test_resume_all_during_the_months_hold_records_and_says_it_holds_again(
    backend: Backend,
) -> None:
    backend.control.set_store(True, MONTH, datetime.now(UTC))
    resumed = cli(backend, "resume", "--all")
    assert resumed.exit_code == 0, resumed.output
    assert resumed.output.splitlines() == [
        "resume recorded for the whole store",
        f"{LATER}; until then runs go on",
        AGAIN,
    ]
    assert not backend.control.store_control().paused


def test_resume_all_is_unchanged_when_the_read_before_it_fails(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(*_: object) -> dict[str, object]:
        raise OSError("unreadable")

    backend.control.set_store(True, MONTH, datetime.now(UTC))
    monkeypatch.setattr(control_commands, "_store_record", unreadable)
    resumed = cli(backend, "resume", "--all")
    assert resumed.exit_code == 0
    assert (
        resumed.output == f"resume recorded for the whole store\n{LATER}; until then runs go on\n"
    )
    assert not backend.control.store_control().paused


def test_pause_all_under_the_months_hold_takes_it_over(backend: Backend, prepared: Path) -> None:
    run_id = queued(backend, prepared)
    backend.control.set_store(True, MONTH, datetime.now(UTC))
    paused = cli(backend, "pause", "--all")
    assert paused.exit_code == 0, paused.output
    assert paused.output.splitlines() == [
        "pause recorded for the whole store",
        f"{LATER}; until then runs go on",
    ]
    assert (
        cli(backend, "status", run_id)
        .output.splitlines()[-1]
        .startswith("store      pause asked 20")
    )
    assert cli(backend, "runs").output.startswith("store pause asked 20")


def test_resume_all_after_an_owner_pause_adds_no_line(backend: Backend) -> None:
    assert cli(backend, "pause", "--all").exit_code == 0
    assert AGAIN not in cli(backend, "resume", "--all").output

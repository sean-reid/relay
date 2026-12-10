from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from control_fixture import damage_run_control, go, stored_text
from idp_fixture import SUB, FakeIdp
from test_remote import cli, login, run_id, runner
from test_remote import configured as configured
from test_remote import prepared as prepared

import relay_cli.control as control_commands
from api_server import READ_ONLY, access_token
from records_fixture import damage_task, make_task
from relay_cli.main import app
from relay_domain.control import Wanted
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState
from relay_store import report as reports
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
LATER = "the controller applies it at its next step"


def test_pause_resume_and_cancel_are_recorded_through_the_api_by_prefix(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    paused = cli("pause", identifier[:8])
    assert paused.exit_code == 0, paused.output
    assert paused.output.splitlines() == [
        f"pause recorded for run {identifier}",
        f"{LATER}; the attempt in progress, if any, finishes first; until then the run goes on",
    ]
    stored = cloud.control.control(identifier)
    assert stored is not None
    assert (stored.wanted, stored.requested_by.id) == (Wanted.PAUSED, SUB)
    assert cloud.records.run(identifier).state is RunState.QUEUED

    again = cli("pause", identifier)
    assert again.output.startswith(f"pause was already asked for run {identifier} 20")
    assert again.output.strip().endswith(", not applied yet")

    resumed = cli("resume", identifier)
    assert resumed.output.splitlines() == [
        f"resume recorded for run {identifier}",
        "the run needs no change, so the controller has nothing to apply",
    ]
    cancelled = cli("cancel", identifier, "--yes")
    assert cancelled.output.splitlines()[0] == f"cancel recorded for run {identifier}"
    control = cloud.control.control(identifier)
    assert control is not None
    assert (control.wanted, control.version) == (Wanted.CANCELLED, 2)


def test_each_refusal_is_one_line_through_the_api(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    waiting = run_id(cli("submit", str(prepared), "--idempotency-key", "a"))
    cancelling = run_id(cli("submit", str(prepared), "--idempotency-key", "b"))
    ended = run_id(cli("submit", str(prepared), "--idempotency-key", "c"))
    assert cli("cancel", cancelling, "--yes").exit_code == 0
    go(cloud.records, ended, RunState.RUNNING)
    go(cloud.records, ended, RunState.FAILED, 2)
    for arguments, code in (
        (("resume", waiting), "not_paused"),
        (("pause", cancelling), "cancelling"),
        (("resume", cancelling), "cancelling"),
        (("pause", ended), "run_finished"),
    ):
        result = cli(*arguments)
        assert (result.exit_code, result.output.strip()) == (1, control_commands.REFUSALS[code])
    assert cloud.control.control(ended) is None


def test_a_damaged_control_is_refused_through_the_api_and_left_alone(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    assert cli("pause", identifier).exit_code == 0
    damage_run_control(cloud.records, identifier, "{not json secret")
    result = cli("cancel", identifier, "--yes")
    assert (result.exit_code, result.output.strip()) == (
        1,
        control_commands.REFUSALS["damaged_control"],
    )
    assert stored_text(cloud.records, identifier) == "{not json secret"


def test_a_cancel_is_refused_through_the_api_while_a_task_record_cannot_be_read(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    damage_task(cloud.records, make_task(cloud.records, identifier))
    result = cli("cancel", identifier, "--yes")
    assert (result.exit_code, result.output.strip()) == (
        1,
        control_commands.REFUSALS["damaged_records"],
    )
    assert cloud.control.control(identifier) is None


def test_a_read_only_login_is_refused_and_nothing_is_recorded(
    configured: str, prepared: Path, idp: FakeIdp, auth_directory: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    login(idp, auth_directory, token=access_token(idp, READ_ONLY))
    for arguments in (("pause", identifier), ("cancel", identifier, "--yes"), ("pause", "--all")):
        assert cli(*arguments).exit_code == 1
    assert cloud.control.control(identifier) is None
    assert not cloud.control.store_control().paused


def test_cancel_asks_on_a_terminal_and_refuses_without_one_through_the_api(
    configured: str, prepared: Path, cloud: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    refused = cli("cancel", identifier)
    assert refused.exit_code == 2
    assert "pass --yes" in refused.output
    assert cloud.control.control(identifier) is None

    monkeypatch.setattr(control_commands, "interactive", lambda: True)
    declined = runner.invoke(app, ["cancel", identifier[:8]], input="n\n")
    assert declined.exit_code == 1
    assert cloud.control.control(identifier) is None
    accepted = runner.invoke(app, ["cancel", identifier[:8]], input="y\n")
    assert accepted.exit_code == 0
    assert cloud.control.control(identifier) is not None


def test_pause_and_resume_all_hold_and_release_the_store_through_the_api(
    configured: str, cloud: Backend
) -> None:
    paused = cli("pause", "--all")
    assert paused.output.splitlines() == [
        "pause recorded for the whole store",
        f"{LATER}; until then runs go on",
    ]
    assert cloud.control.store_control().paused
    assert cli("pause", "--all").output.strip() == "the store was already paused"
    assert cli("resume", "--all").output.splitlines()[0] == "resume recorded for the whole store"
    assert not cloud.control.store_control().paused
    assert cli("resume", "--all").output.strip() == "the store was already not paused"


def test_a_resume_dated_before_the_pause_is_a_clock_refusal_through_the_api(
    configured: str, cloud: Backend
) -> None:
    cloud.control.set_store(True, OWNER, datetime.now(UTC) + timedelta(days=30))
    result = cli("resume", "--all")
    assert (result.exit_code, result.output.strip()) == (1, control_commands.REFUSALS["clock"])


def test_status_and_runs_show_a_waiting_request_and_a_paused_store_through_the_api(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    data = reports.build(cloud.records, cloud.inputs, cloud.evidence, identifier)
    before = cli("runs").output
    assert cli("status", identifier).output == reports.status(data)

    assert cli("pause", identifier).exit_code == 0
    assert cli("pause", "--all").exit_code == 0
    status = cli("status", identifier[:8]).output
    assert status.startswith(reports.status(data))
    extra = status.removeprefix(reports.status(data)).splitlines()
    assert extra[0].startswith("control    pause asked 20")
    assert extra[0].endswith(", not applied yet")
    assert extra[1].startswith("store      pause asked 20")

    banner, *rest = cli("runs").output.splitlines()
    assert banner.startswith("store pause asked 20")
    assert "\n".join(rest) + "\n" == before

    go(cloud.records, identifier, RunState.PAUSED)
    assert "control    " not in cli("status", identifier).output


def test_status_names_a_control_that_cannot_be_read_through_the_api(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    assert cli("pause", identifier).exit_code == 0
    damage_run_control(cloud.records, identifier)
    data = reports.build(cloud.records, cloud.inputs, cloud.evidence, identifier)
    result = cli("status", identifier)
    assert result.exit_code == 0
    assert (
        result.output == reports.status(data) + "control    stored in a form that cannot be read\n"
    )


def test_end_of_input_at_the_cancel_confirmation_records_nothing_through_the_api(
    configured: str, prepared: Path, cloud: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    monkeypatch.setattr(control_commands, "interactive", lambda: True)
    result = runner.invoke(app, ["cancel", identifier], input="")
    assert result.exit_code == 1
    assert cloud.control.control(identifier) is None


def test_the_months_hold_is_named_and_resume_all_says_it_holds_again_through_the_api(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    month = Actor(kind=ActorKind.CONTROLLER, id="month-limit")
    cloud.control.set_store(True, month, datetime(2026, 11, 1, 3, 0, tzinfo=UTC))
    held = "held: the month's spending limit is reached (2026-11)"

    assert cli("runs").output.splitlines()[0] == f"store {held}"
    assert cli("status", identifier).output.splitlines()[-1] == f"store      {held}"

    resumed = cli("resume", "--all")
    assert resumed.exit_code == 0, resumed.output
    assert resumed.output.splitlines()[-1] == (
        "the loop holds again while the month's limit is reached"
    )
    assert not cloud.control.store_control().paused

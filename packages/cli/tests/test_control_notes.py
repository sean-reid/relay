from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from idp_fixture import CLIENT_ID, FakeIdp
from test_remote import login, runner

from api_server import serve
from relay_cli.auth import LoginRequiredError
from relay_cli.main import app
from relay_store import report as reports

RUN_ID = "abcdef12-0000-4000-8000-000000000000"
RUN: dict[str, Any] = {
    "run_id": RUN_ID,
    "state": "queued",
    "version": 1,
    "project_id": "demo",
    "repository": "OWNER/REPO",
    "target_branch": "main",
    "source_commit": "1" * 40,
    "input_revision": "2" * 64,
    "budget_total_usd": "20.00",
    "submitted_at": "2026-11-26T10:00:00Z",
    "deadline_at": "2026-11-26T22:00:00Z",
}
DETAIL: dict[str, Any] = {
    "run": RUN,
    "tasks": [],
    "candidate": None,
    "pull_request": None,
    "control": None,
    "control_damaged": False,
}
NORMAL = reports.status(DETAIL)
LISTED = f"{RUN_ID}  {RUN['state']:<18}  {RUN['submitted_at']}  demo\n"
CONTROLS: dict[str, Any] = {
    "a server error": HTTPException(500),
    "an API that predates the routes": None,
    "a reply with no changed_at": {"paused": True},
    "a reply that is not a record": ["paused"],
}


@pytest.fixture
def served(
    idp: FakeIdp, auth_directory: Path, monkeypatch: pytest.MonkeyPatch, request: Any
) -> Iterator[list[str]]:
    reply = request.param
    fake = FastAPI()
    asked: list[str] = []

    @fake.get("/runs")
    def listing() -> dict[str, Any]:
        asked.append("/runs")
        return {"items": [{"run": RUN, "summary": None}], "next": None}

    @fake.get(f"/runs/{RUN_ID}")
    def detail() -> dict[str, Any]:
        asked.append(f"/runs/{RUN_ID}")
        return DETAIL

    if reply is not None:

        @fake.get("/control")
        def control() -> Any:
            asked.append("/control")
            if isinstance(reply, HTTPException):
                raise reply
            return reply

    with serve(fake) as url:
        monkeypatch.setenv("RELAY_API_URL", url)
        monkeypatch.setenv("RELAY_AUTH_URL", idp.url)
        monkeypatch.setenv("RELAY_AUTH_ISSUER", idp.issuer)
        monkeypatch.setenv("RELAY_CLI_CLIENT_ID", CLIENT_ID)
        login(idp, auth_directory)
        yield asked


def at_most_one_line(stderr: str) -> None:
    assert len(stderr.strip().splitlines()) <= 1
    assert "Traceback" not in stderr


@pytest.mark.parametrize("served", CONTROLS.values(), ids=CONTROLS.keys(), indirect=True)
def test_status_prints_the_report_and_exits_0_whatever_the_store_read_does(
    served: list[str],
) -> None:
    result = runner.invoke(app, ["status", RUN_ID])
    assert result.exit_code == 0, result.output
    assert result.stdout == NORMAL
    at_most_one_line(result.stderr)
    assert served[0] == f"/runs/{RUN_ID}"
    assert served.count(f"/runs/{RUN_ID}") == 1


@pytest.mark.parametrize("served", CONTROLS.values(), ids=CONTROLS.keys(), indirect=True)
def test_runs_prints_the_list_and_exits_0_whatever_the_store_read_does(
    served: list[str],
) -> None:
    result = runner.invoke(app, ["runs"])
    assert result.exit_code == 0, result.output
    assert result.stdout == LISTED
    at_most_one_line(result.stderr)


@pytest.mark.parametrize("served", [{"paused": True}], indirect=True)
def test_a_control_reply_that_names_no_time_leaves_one_line_on_stderr(served: list[str]) -> None:
    result = runner.invoke(app, ["status", RUN_ID])
    assert result.stderr.strip() == "the store's pause was not read: KeyError"


@pytest.mark.parametrize("served", [HTTPException(500)], indirect=True)
def test_a_failing_control_read_is_tried_once(served: list[str]) -> None:
    runner.invoke(app, ["status", RUN_ID])
    assert served.count("/control") == 1


@pytest.mark.parametrize("served", [{"paused": False}], indirect=True)
def test_a_login_that_fails_after_the_report_leaves_the_output_alone(
    served: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def token(*arguments: Any) -> str:
        calls.append(1)
        if len(calls) > 1:
            raise LoginRequiredError("not logged in; run agentctl login")
        return "token"

    monkeypatch.setattr("relay_cli.remote_commands.access_token", token)
    result = runner.invoke(app, ["status", RUN_ID])
    assert result.exit_code == 0, result.output
    assert result.stdout == NORMAL
    assert (
        result.stderr.strip() == "the store's pause was not read: not logged in; run agentctl login"
    )

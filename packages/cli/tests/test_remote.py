import _thread
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from idp_fixture import CLIENT_ID, FakeIdp
from typer.testing import CliRunner, Result

import relay_cli.remote_submit as remote_submit
from api_server import READ_ONLY, access_token, make_app, serve
from records_fixture import damage_run
from relay_auth.netio import Reply
from relay_auth.netio import send as real_send
from relay_cli.auth import Tokens
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_cli.tokenstore import FileStore
from relay_domain.states import TaskState
from relay_domain.summary import RunSummary
from relay_store import report as reports
from relay_store.backend import Backend
from relay_store.s3 import S3Inputs
from repo_fixture import Repo

pytestmark = pytest.mark.docker

runner = CliRunner()


def login(idp: FakeIdp, auth_directory: Path, token: str | None = None, **stored: Any) -> None:
    fields: dict[str, Any] = {
        "access_token": token or access_token(idp),
        "refresh_token": None,
        "expires_at": time.time() + 3600,
        "email": "owner@example.com",
        "sub": "owner",
        **stored,
    }
    FileStore(auth_directory).set(CLIENT_ID, Tokens(**fields).dump())


@pytest.fixture
def configured(
    api: str, idp: FakeIdp, auth_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> str:
    monkeypatch.setenv("RELAY_API_URL", api)
    monkeypatch.setenv("RELAY_AUTH_URL", idp.url)
    monkeypatch.setenv("RELAY_AUTH_ISSUER", idp.issuer)
    monkeypatch.setenv("RELAY_CLI_CLIENT_ID", CLIENT_ID)
    login(idp, auth_directory)
    return api


@pytest.fixture
def prepared(repo: Repo, handoff: Path) -> Path:
    (handoff / "attachments").mkdir()
    (handoff / "attachments" / "notes.pdf").write_bytes(b"%PDF-1.7 demo")
    assert prepare(handoff, repo.root).ready
    return handoff


def run_id(result: Result) -> str:
    assert result.exit_code == 0, result.output
    return result.output.split()[1]


def cli(*arguments: str) -> Result:
    return runner.invoke(app, list(arguments))


def uploads_left(cloud: Backend) -> list[str]:
    assert isinstance(cloud.inputs, S3Inputs)
    pages = cloud.inputs.client.get_paginator("list_objects_v2")
    found = pages.paginate(Bucket=cloud.inputs.bucket, Prefix="uploads/")
    return [item["Key"] for page in found for item in page.get("Contents", [])]


def test_submit_uploads_with_presigned_puts_and_queues_the_run(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    result = cli("submit", str(prepared))
    identifier = run_id(result)
    assert result.output == f"run {identifier}  queued\n"
    run = cloud.records.run(identifier)
    index = cloud.inputs.index(run.input_revision)
    for entry in index.files:
        stored = cloud.inputs.input_file(run.input_revision, entry.path)
        assert stored.read_bytes() == (prepared / entry.path).read_bytes()
    assert uploads_left(cloud) == []


def test_submitting_again_returns_the_same_run_and_a_new_key_queues_another(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    first = run_id(cli("submit", str(prepared)))
    again = cli("submit", str(prepared))
    assert again.output == f"run {first}  queued  (already submitted)\n"
    second = run_id(cli("submit", str(prepared), "--idempotency-key", "second-pass"))
    assert second != first
    assert {item.run_id for item in cloud.records.runs().runs} == {first, second}


def test_the_same_key_with_a_changed_bundle_is_refused(
    configured: str, prepared: Path, repo: Repo, cloud: Backend
) -> None:
    assert cli("submit", str(prepared), "--idempotency-key", "k").exit_code == 0
    (prepared / "brief.md").write_text("# Goal\n\nSomething else entirely.\n")
    assert prepare(prepared, repo.root).ready
    result = cli("submit", str(prepared), "--idempotency-key", "k")
    assert result.exit_code == 1
    assert "key" in result.output
    assert len(cloud.records.runs().runs) == 1


def test_a_file_changed_after_prepare_is_reported_and_nothing_is_queued(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    original = (prepared / "brief.md").read_bytes()
    (prepared / "brief.md").write_bytes(bytes(len(original)))
    (prepared / "attachments" / "notes.pdf").write_bytes(b"shorter")
    result = cli("submit", str(prepared))
    assert result.exit_code == 1
    assert "the directory changed since prepare: brief.md changed since prepare" in result.output
    assert (
        "the directory changed since prepare: attachments/notes.pdf changed since prepare"
        in result.output
    )
    assert cloud.records.runs().runs == ()
    assert uploads_left(cloud) == []


def test_a_file_replaced_in_the_bucket_before_the_run_is_queued_is_a_422_with_problems(
    api: str,
    prepared: Path,
    cloud: Backend,
    idp: FakeIdp,
    auth_directory: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(cloud.inputs, S3Inputs)
    inputs = cloud.inputs

    class Replacing(S3Inputs):
        def accept(self, upload_id: str, *args: Any, **kwargs: Any) -> Any:
            self.client.put_object(
                Bucket=self.bucket, Key=f"uploads/{upload_id}/files/brief.md", Body=b"swapped\n"
            )
            return super().accept(upload_id, *args, **kwargs)

    swapped = Replacing(inputs.bucket, inputs.client, inputs.cache)
    with serve(make_app(replace(cloud, inputs=swapped), idp)) as url:
        monkeypatch.setenv("RELAY_API_URL", url)
        monkeypatch.setenv("RELAY_AUTH_URL", idp.url)
        monkeypatch.setenv("RELAY_AUTH_ISSUER", idp.issuer)
        monkeypatch.setenv("RELAY_CLI_CLIENT_ID", CLIENT_ID)
        login(idp, auth_directory)
        result = cli("submit", str(prepared))
    assert result.exit_code == 1
    assert "problem: brief.md does not match the bundle index" in result.output
    assert "nothing was queued" in result.output
    assert cloud.records.runs().runs == ()


def test_no_login_says_to_log_in_and_exits_without_a_traceback(
    configured: str, prepared: Path, auth_directory: Path
) -> None:
    FileStore(auth_directory).delete(CLIENT_ID)
    for arguments in (["submit", str(prepared)], ["runs"], ["status", "abcdef12"]):
        result = cli(*arguments)
        assert result.exit_code == 1
        assert "run agentctl login" in result.output
        assert isinstance(result.exception, SystemExit)


def test_an_expired_login_says_to_log_in(
    configured: str, prepared: Path, idp: FakeIdp, auth_directory: Path
) -> None:
    login(idp, auth_directory, expires_at=time.time() - 10)
    result = cli("runs")
    assert result.exit_code == 1
    assert "run agentctl login" in result.output
    assert isinstance(result.exception, SystemExit)


def test_a_token_without_the_write_scope_reads_but_cannot_submit(
    configured: str, prepared: Path, idp: FakeIdp, auth_directory: Path, cloud: Backend
) -> None:
    login(idp, auth_directory, token=access_token(idp, READ_ONLY))
    assert cli("runs").exit_code == 0
    result = cli("submit", str(prepared))
    assert result.exit_code == 1
    assert "scope" in result.output
    assert cloud.records.runs().runs == ()


def test_a_token_from_another_client_is_refused(
    configured: str, idp: FakeIdp, auth_directory: Path
) -> None:
    login(idp, auth_directory, token=access_token(idp, client_id="someone-else"))
    result = cli("runs")
    assert result.exit_code == 1
    assert "run agentctl login" in result.output


def test_runs_names_a_run_whose_record_cannot_be_read(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    good = run_id(cli("submit", str(prepared), "--idempotency-key", "k1"))
    bad = run_id(cli("submit", str(prepared), "--idempotency-key", "k2"))
    damage_run(cloud.records, bad)
    result = cli("runs")
    assert result.exit_code == 0, result.output
    assert good[:8] in result.output
    assert f"records that cannot be read: {bad}" in result.output


def test_runs_pages_with_a_cursor_and_filters_by_state(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    ids = [run_id(cli("submit", str(prepared), "--idempotency-key", f"k{n}")) for n in range(3)]
    first = cli("runs", "--limit", "2")
    lines = first.output.splitlines()
    assert [line.split()[0] for line in lines[:2]] == ids[::-1][:2]
    assert lines[2].startswith("more: agentctl runs --before ")
    cursor = lines[2].rsplit(" ", 1)[1]
    last = cli("runs", "--limit", "2", "--before", cursor)
    assert [line.split()[0] for line in last.output.splitlines()] == [ids[0]]
    everything = cli("runs", "--all", "--limit", "1")
    assert [line.split()[0] for line in everything.output.splitlines()] == ids[::-1]
    assert cli("runs", "--state", "queued").output.count("queued") == 3
    assert cli("runs", "--state", "running").output == ""


ONE_RUN = {
    "run_id": "abcdef12-0000-4000-8000-000000000000",
    "state": "queued",
    "submitted_at": "2026-11-26T10:00:00Z",
    "project_id": "demo",
}


@pytest.mark.parametrize(
    "item",
    [{"run_id": ONE_RUN["run_id"]}, {"run": "abcdef12"}, {"run": [1]}, {"run": None}, "text", 4],
)
def test_an_api_that_lists_runs_in_the_older_shape_is_named_in_one_sentence(
    configured: str, monkeypatch: pytest.MonkeyPatch, item: Any
) -> None:
    old = FastAPI()

    @old.get("/runs")
    def listing() -> dict[str, Any]:
        return {"items": [item], "next": None}

    with serve(old) as url:
        monkeypatch.setenv("RELAY_API_URL", url)
        for arguments in (["runs"], ["status", "abcdef12"]):
            result = cli(*arguments)
            assert result.exit_code != 0, result.output
            assert "older shape than this CLI reads" in result.output
            assert "Traceback" not in result.output
            assert not isinstance(result.exception, (KeyError, TypeError, AttributeError))


def test_an_item_with_no_summary_key_reads_as_a_run_with_no_summary(
    configured: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = FastAPI()

    @old.get("/runs")
    def listing() -> dict[str, Any]:
        return {
            "items": [{"run": ONE_RUN}, {"run": ONE_RUN, "summary": {"tasks": "x"}}],
            "next": None,
        }

    with serve(old) as url:
        monkeypatch.setenv("RELAY_API_URL", url)
        result = cli("runs")
        assert result.exit_code == 0, result.output
        assert (
            result.output.splitlines()
            == [f"{ONE_RUN['run_id']}  queued              2026-11-26T10:00:00Z  demo"] * 2
        )


def test_runs_shows_the_summary_the_api_lists_beside_each_run(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    with_summary = run_id(cli("submit", str(prepared), "--idempotency-key", "k1"))
    without = run_id(cli("submit", str(prepared), "--idempotency-key", "k2"))
    cloud.records.save_summary(
        RunSummary(
            schema_version="1.0",
            run_id=with_summary,
            tasks={**dict.fromkeys(TaskState, 0), TaskState.ACCEPTED: 2, TaskState.PENDING: 1},
            attempts=3,
            settled_usd=Decimal("0.0792"),
            updated_at=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        )
    )
    lines = {line.split()[0]: line for line in cli("runs").output.splitlines()}
    assert lines[with_summary].endswith("  2/3 tasks  $0.0792")
    assert "tasks" not in lines[without]


def test_status_and_report_match_the_store_for_a_full_id_and_a_prefix(
    configured: str, prepared: Path, cloud: Backend
) -> None:
    identifier = run_id(cli("submit", str(prepared)))
    data = reports.build(cloud.records, cloud.inputs, cloud.evidence, identifier)
    for reference in (identifier, identifier[:8]):
        assert cli("status", reference).output == reports.status(data)
        assert cli("report", reference).output == reports.render(data)
        as_json = cli("report", reference, "--json").output
        assert as_json.strip().startswith("{")
        assert f'"run_id": "{identifier}"' in as_json


def test_an_unknown_prefix_names_the_problem(configured: str, prepared: Path) -> None:
    run_id(cli("submit", str(prepared)))
    result = cli("status", "ffffffff")
    assert result.exit_code == 2
    assert "no run ffffffff" in result.output
    assert cli("status", "abc").exit_code == 2


def test_publish_as_the_owner_says_it_needs_the_file_store_when_only_an_api_is_configured(
    configured: str, prepared: Path
) -> None:
    result = cli("publish", "abcdef12", "--as", "owner")
    assert result.exit_code == 2
    assert "file store only" in result.output


def test_an_interrupt_during_submit_exits_130_without_a_traceback_and_queues_nothing(
    configured: str, prepared: Path, cloud: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []

    def interrupting(method: str, url: str, **options: Any) -> Reply:
        reply = real_send(method, url, **options)
        if method == "PUT" and not sent:
            sent.append(url)
            _thread.interrupt_main()
        return reply

    monkeypatch.setattr(remote_submit, "send", interrupting)
    result = cli("submit", str(prepared))
    assert result.exit_code == 130
    assert "interrupted" in result.output
    assert isinstance(result.exception, SystemExit)
    assert cloud.records.runs().runs == ()
    assert uploads_left(cloud) == []

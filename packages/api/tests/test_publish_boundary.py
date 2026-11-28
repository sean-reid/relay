"""A request made through the real API is acted on by `agentctl publish --requested`.

Both halves run over the same DynamoDB Local table and the same S3 bucket. The remote is a bare
repository on disk, standing where github.com would and the GitHub edge is the local stand-in the publish tests use.
"""

import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_github import APP_ID, FakeGitHub, private_pem
from idp_fixture import FakeIdp
from slice_support import init_repo, scripted, submit_slice_to
from typer.testing import CliRunner

from api_server import call
from relay_cli.main import app
from relay_controller.local import carry
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_publish import publish as publication
from relay_publish.publish import branch_name
from relay_store import backend as selection
from relay_store.backend import Backend
from relay_store.s3 import S3Inputs
from repo_fixture import Repo, isolated_git

pytestmark = pytest.mark.docker

START = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
runner = CliRunner()


class Carried:
    def __init__(self, backend: Backend, repo: Repo, remote: Path, run: RunRecord) -> None:
        self.backend = backend
        self.repo = repo
        self.remote = remote
        self.run = run
        self.branch = branch_name(run.run_id)

    def detail(self, api: str, idp: FakeIdp) -> dict[str, Any]:
        found: dict[str, Any] = call(api, idp, "GET", f"/runs/{self.run.run_id}").json()
        return found

    def ask(self, api: str, idp: FakeIdp) -> Any:
        version = self.backend.records.run(self.run.run_id).version
        return call(
            api, idp, "POST", f"/runs/{self.run.run_id}/publish", json={"expected_version": version}
        )

    def pass_over(self) -> Any:
        return runner.invoke(app, ["publish", "--requested"])

    def remote_head(self) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.remote), "rev-parse", "--verify", "--quiet", self.branch],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip()


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    fake.installed.add("OWNER/REPO")
    fake.start()
    key = tmp_path / "app.pem"
    key.write_bytes(private_pem(fake.key))
    key.chmod(0o600)
    monkeypatch.setenv("RELAY_GITHUB_APP_ID", APP_ID)
    monkeypatch.setenv("RELAY_GITHUB_APP_KEY_FILE", str(key))
    monkeypatch.setenv("RELAY_GITHUB_API", fake.url)
    yield fake
    fake.stop()


@pytest.fixture
def machine(
    cloud: Backend,
    s3: S3Inputs,
    api: str,
    tmp_path: Path,
    table: str,
    s3_endpoint: str,
    dynamodb_endpoint: str,
    evidence_bucket: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Carried:
    """The machine that carried a run: its workspace is on this disk, its backend is the cloud's."""
    for name, value in {
        selection.TABLE: table,
        selection.BUCKET: s3.bucket,
        selection.EVIDENCE_BUCKET: evidence_bucket,
        selection.WORK: str(tmp_path / "work"),
        selection.DYNAMODB_ENDPOINT: dynamodb_endpoint,
        selection.S3_ENDPOINT: s3_endpoint,
        "RELAY_API_URL": api,
        "RELAY_ENV_FILE": str(tmp_path / "env"),
        "RELAY_AUTH_DIR": str(tmp_path / "auth"),
    }.items():
        monkeypatch.setenv(name, value)
    repo = init_repo(tmp_path / "project")
    run_id = submit_slice_to(repo, cloud.records, cloud.inputs)
    ticks = iter(range(100_000))

    def clock() -> datetime:
        return START + timedelta(seconds=next(ticks))

    run = carry(cloud.records, cloud.inputs, cloud.scratch, run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    repo.git("push", "--quiet", str(remote), "HEAD:refs/heads/main")
    monkeypatch.setattr(publication, "default_remote", lambda repository, app=False: str(remote))
    return Carried(cloud, repo, remote, run)


def test_a_dashboard_request_is_published_by_the_machine_that_holds_the_repository(
    machine: Carried, api: str, idp: FakeIdp, github: FakeGitHub
) -> None:
    run_id = machine.run.run_id
    idle = machine.pass_over()
    assert (idle.exit_code, idle.output) == (0, "")
    assert machine.backend.records.run(run_id).state is RunState.PUBLISHING
    assert github.requests == []

    asked = machine.ask(api, idp)
    assert asked.status_code == 202, asked.text
    assert machine.detail(api, idp)["pull_request"] is None
    assert machine.remote_head() == ""

    result = machine.pass_over()
    assert result.exit_code == 0, result.output
    (pull,) = github.pulls
    assert result.output == f"{run_id}  {machine.branch}  {pull['html_url']}\n"
    candidate = machine.backend.records.candidate(run_id)
    assert candidate is not None
    assert machine.remote_head() == candidate.head

    shown = machine.detail(api, idp)
    assert shown["run"]["state"] == "completed_with_pr"
    assert shown["pull_request"] == pull["html_url"]
    assert shown["publish_request"]["problem"] is None
    move = machine.backend.records.events(run_id)[-1]
    assert (move.new_state, move.evidence) == ("completed_with_pr", (pull["html_url"],))
    assert (
        move.rationale
        == f"published as {machine.branch}; the owner requested it from the dashboard"
    )

    again = machine.pass_over()
    assert (again.exit_code, again.output) == (0, "")
    assert len(github.pulls) == 1


def test_a_pass_that_fails_records_the_problem_and_a_retry_publishes(
    machine: Carried, api: str, idp: FakeIdp, github: FakeGitHub
) -> None:
    run_id = machine.run.run_id
    machine.repo.git("push", "--quiet", str(machine.remote), f"HEAD:refs/heads/{machine.branch}")
    assert machine.ask(api, idp).status_code == 202

    failed = machine.pass_over()
    assert failed.exit_code == 1
    assert failed.output.startswith(f"{run_id}  failed: ")
    assert github.pulls == []
    shown = machine.detail(api, idp)
    assert shown["run"]["state"] == "publishing"
    request = shown["publish_request"]
    assert request["attempted_at"] is not None
    assert f"already has {machine.branch}" in request["problem"]
    assert request["problem"].endswith(".")
    assert "\n" not in request["problem"]
    assert failed.output == f"{run_id}  failed: {request['problem']}\n"

    quiet = machine.pass_over()
    assert (quiet.exit_code, quiet.output) == (0, "")

    subprocess.run(
        ["git", "-C", str(machine.remote), "branch", "--delete", "--force", machine.branch],
        check=True,
        capture_output=True,
    )
    assert machine.ask(api, idp).status_code == 202
    assert machine.detail(api, idp)["publish_request"]["problem"] is None
    done = machine.pass_over()
    assert done.exit_code == 0, done.output
    assert machine.detail(api, idp)["run"]["state"] == "completed_with_pr"
    assert len(github.pulls) == 1


def test_requested_and_a_run_together_are_a_usage_error() -> None:
    both = runner.invoke(app, ["publish", "--requested", "abcd1234"])
    neither = runner.invoke(app, ["publish"])
    owner = runner.invoke(app, ["publish", "--requested", "--as", "owner"])
    assert (both.exit_code, neither.exit_code, owner.exit_code) == (2, 2, 2)

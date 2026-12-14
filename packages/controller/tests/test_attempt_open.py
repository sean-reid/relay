"""agentctl attempt open on a real failed attempt, from the file store and through the API over
each store."""

import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from api_cli_support import api_over, configure
from carry_support import Clock, work
from carry_support import backend as backend
from idp_fixture import FakeIdp
from slice_support import altered, scripted, submit_slice_to, write
from typer.testing import CliRunner, Result

from api_server import access_token, call
from relay_cli.main import app
from relay_domain.states import AttemptState, RunState
from relay_store.backend import Backend, file_backend
from relay_store.bundles import FileBundles
from repo_fixture import Repo

WRONG = "nothing to see here\n"
RIGHT = "reach\n"


class Opening:
    """A run whose first attempt at `api` was refused by a check and whose second passed."""

    def __init__(
        self, backend: Backend, repo: Repo, run_id: str, directory: Path, via: str, args: list[str]
    ) -> None:
        self.backend, self.repo, self.run_id = backend, repo, run_id
        self.directory, self.via, self._args = directory, via, args

    def invoke(self, *words: str, into: Path | None = None, repo: Path | None = None) -> Result:
        flags = ["--repo", str(repo or self.repo.root), *self._args]
        if into is not None:
            flags += ["--into", str(into)]
        return CliRunner().invoke(app, ["attempt", "open", *words, *flags])

    @property
    def through_api(self) -> bool:
        return self.via != "store"

    @property
    def commit(self) -> str:
        first = self.backend.records.attempts(self.run_id, "api")[0]
        assert first.result is not None
        assert first.result.candidate_commit is not None
        return first.result.candidate_commit


def git(directory: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(directory), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


@pytest.fixture(params=["store", "api", "cloud-api"])
def opening(
    request: pytest.FixtureRequest,
    repo: Repo,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Opening]:
    """The file store read directly, the file store through the API, and the cloud store
    through the API."""
    cloud: bool = request.param == "cloud-api"
    backend: Backend = (
        request.getfixturevalue("cloud") if cloud else file_backend(tmp_path / "store")
    )
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", RIGHT)))
    work(backend, run_id, clock, scripted(script))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with ExitStack() as stack:
        args = ["--store", str(backend.scratch.root)]
        if request.param != "store":
            idp = stack.enter_context(FakeIdp())
            url = stack.enter_context(api_over(backend, idp))
            configure(monkeypatch, idp, url, tmp_path / "auth", access_token(idp))
            args = []
        yield Opening(backend, repo, run_id, tmp_path / "opened", request.param, args)


def test_the_commit_that_failed_is_checked_out_on_top_of_its_base(opening: Opening) -> None:
    done = opening.invoke(opening.run_id[:8], "api", "1", into=opening.directory)
    assert done.exit_code == 0, done.output
    where = opening.directory
    assert git(where, "rev-parse", "HEAD") == opening.commit
    assert git(where, "branch", "--show-current") == "relay/api-1"
    assert (where / "src" / "api.txt").read_text() == WRONG
    assert git(where, "status", "--porcelain") == ""
    attempt = opening.backend.records.attempts(opening.run_id, "api")[0]
    assert attempt.state is AttemptState.REJECTED
    git(where, "merge-base", "--is-ancestor", attempt.base_commit, opening.commit)
    assert opening.directory.name in done.output
    assert "failed  api-has-reach" in done.output


def test_the_record_names_the_failed_check_its_command_and_its_image(opening: Opening) -> None:
    done = opening.invoke(opening.run_id, "api", "1", into=opening.directory)
    assert done.exit_code == 0, done.output
    record = (opening.directory / "RELAY-ATTEMPT.md").read_text()
    assert f"run {opening.run_id}" in record
    assert "api-has-reach  failed, exit status 1" in record
    assert "argv     grep -q reach src/api.txt" in record
    assert "relay-python:" in record
    assert "shell@project" in record
    assert "docker run --rm --network none" in record
    assert "git ls-files -z | tar" in record
    assert "$PWD" not in record
    assert "does not mount the installed dependencies" in record
    assert f"agentctl attempt open {opening.run_id} api 1 --run-check api-has-reach" in record
    assert (opening.directory / ".relay-attempt" / "logs" / "api-has-reach.log").is_file()
    assert "not kept" not in record
    assert git(opening.directory, "status", "--porcelain") == ""


def test_the_last_attempt_is_the_default_and_an_accepted_one_opens_from_its_task(
    opening: Opening,
) -> None:
    done = opening.invoke(opening.run_id, "api", into=opening.directory)
    assert done.exit_code == 0, done.output
    assert (opening.directory / "src" / "api.txt").read_text() == RIGHT
    assert git(opening.directory, "branch", "--show-current") == "relay/api-2"
    assert "api-has-reach" in (opening.directory / "RELAY-ATTEMPT.md").read_text()


def test_a_directory_that_exists_is_never_written_over(opening: Opening) -> None:
    opening.directory.mkdir()
    (opening.directory / "mine.txt").write_text("keep\n")
    done = opening.invoke(opening.run_id, "api", "1", into=opening.directory)
    assert done.exit_code == 1
    assert "exists" in done.output
    assert [path.name for path in opening.directory.iterdir()] == ["mine.txt"]


def test_with_no_directory_given_a_new_one_is_made_in_the_temporary_directory(
    opening: Opening, tmp_path: Path
) -> None:
    before = {path.name for path in tmp_path.iterdir()}
    done = opening.invoke(opening.run_id, "api", "1")
    assert done.exit_code == 0, done.output
    (made,) = {path.name for path in tmp_path.iterdir()} - before - {"auth"}
    assert made.startswith("relay-api-1-")
    assert str(tmp_path / made) in done.output


def test_nothing_is_left_when_the_repository_lacks_the_source_commit(
    opening: Opening, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    subprocess.run(["git", "init", "--quiet", str(elsewhere)], check=True)
    subprocess.run(
        ["git", "-C", str(elsewhere), "remote", "add", "origin", "git@github.com:OWNER/REPO.git"],
        check=True,
    )
    done = opening.invoke(opening.run_id, "api", "1", into=opening.directory, repo=elsewhere)
    assert done.exit_code == 1
    assert "does not have commit" in done.output
    assert not opening.directory.exists()


@pytest.mark.parametrize(
    ("words", "code", "said"),
    [
        (["api", "9"], 2, "no attempt 9"),
        (["nope", "1"], 2, "no task nope"),
    ],
)
def test_an_attempt_that_is_not_there_is_refused_plainly(
    opening: Opening, words: list[str], code: int, said: str
) -> None:
    done = opening.invoke(opening.run_id, *words, into=opening.directory)
    assert done.exit_code == code
    assert (said if not opening.through_api else "no such task or attempt") in done.output
    assert not opening.directory.exists()


def test_a_task_id_that_is_not_one_is_refused_before_anything_is_read(opening: Opening) -> None:
    done = opening.invoke(opening.run_id, "Not A Task", into=opening.directory)
    assert done.exit_code == 2
    assert "is not a task id" in done.output
    assert not opening.directory.exists()


def test_an_attempt_whose_bundle_is_gone_says_so_and_leaves_nothing(opening: Opening) -> None:
    attempt = opening.backend.records.attempts(opening.run_id, "api")[0]
    assert attempt.bundle is not None
    bundles = opening.backend.bundles
    if isinstance(bundles, FileBundles):
        (bundles.scratch.run_directory(opening.run_id) / attempt.bundle.name).unlink()
    else:
        bundles.client.delete_object(  # type: ignore[attr-defined]
            Bucket=bundles.bucket,  # type: ignore[attr-defined]
            Key=f"bundles/{opening.run_id}/attempts/api-1.bundle",
        )
    done = opening.invoke(opening.run_id, "api", "1", into=opening.directory)
    assert done.exit_code != 0
    assert "no longer stored" in done.output
    assert not opening.directory.exists()


def test_the_route_needs_a_login_and_names_what_it_cannot_find(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", RIGHT)))
    state = work(backend, run_id, clock, scripted(script)).state
    assert state is RunState.PUBLISHING
    with FakeIdp() as idp, api_over(backend, idp) as url:
        base = f"/runs/{run_id}/tasks/api/attempts"
        assert call(url, idp, "GET", f"{base}/1", token="not-a-token").status_code == 401
        assert call(url, idp, "GET", f"{base}/1/bundle", token="not-a-token").status_code == 401
        found: dict[str, Any] = call(url, idp, "GET", f"{base}/last").json()
        assert found["attempt"]["attempt_id"] == "api-2"
        assert call(url, idp, "GET", f"{base}/9").json()["error"]["code"] == "unknown_attempt"
        assert (
            call(url, idp, "GET", f"{base}/9/bundle").json()["error"]["code"] == "unknown_attempt"
        )
        other = call(url, idp, "GET", f"/runs/{run_id}/tasks/nope/attempts/1")
        assert other.json()["error"]["code"] == "unknown_attempt"
        assert call(url, idp, "GET", f"{base}/one").status_code == 400
        gone = call(
            url, idp, "GET", "/runs/00000000-aaaa-4bbb-8ccc-eeeeeeeeeeee/tasks/api/attempts/1"
        )
        assert gone.json()["error"]["code"] == "unknown_run"
        log = call(url, idp, "GET", f"{base}/1/checks/api-has-reach/log")
        assert log.status_code == 200
        assert log.content == b""
        missing = call(url, idp, "GET", f"{base}/1/checks/not-a-check/log")
        assert missing.json()["error"]["code"] == "no_log"
        assert (
            call(url, idp, "GET", f"{base}/1/checks/api-has-reach/log", token="x").status_code
            == 401
        )
        served = call(url, idp, "GET", f"{base}/1/bundle")
        assert served.status_code == 200
        assert served.headers["content-type"] == "application/octet-stream"
        kept = backend.records.attempts(run_id, "api")[0].bundle
        assert kept is not None
        assert len(served.content) == kept.size


def test_a_bundle_over_what_the_api_serves_is_refused_and_says_the_cap(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", RIGHT)))
    work(backend, run_id, clock, scripted(script))
    monkeypatch.setattr("relay_api.attempts.MAX_BUNDLE_BYTES", 10)
    with FakeIdp() as idp, api_over(backend, idp) as url:
        refused = call(url, idp, "GET", f"/runs/{run_id}/tasks/api/attempts/1/bundle")
    assert refused.status_code == 413
    body = refused.json()["error"]
    assert body["code"] == "too_large"
    assert "at most 10" in body["message"]

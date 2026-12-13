"""--run-check runs a check of an attempt again in the image the worker used."""

import os
import tempfile
from pathlib import Path

import pytest
from carry_support import Clock, work
from slice_support import altered, scripted, submit_slice_to, write
from typer.testing import CliRunner, Result

from relay_cli.main import app
from relay_controller.container import available
from relay_store.backend import Backend, file_backend
from repo_fixture import Repo

pytestmark = pytest.mark.docker

WRONG = "nothing to see here\n"

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))


@pytest.fixture(autouse=True)
def daemon() -> None:
    if not available():
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is not available")
        pytest.skip("Docker is not available")


@pytest.fixture
def run(
    repo: Repo, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Backend, str]:
    backend = file_backend(tmp_path / "store")
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", "reach\n")))
    work(backend, run_id, clock, scripted(script))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return backend, run_id


def rerun(backend: Backend, run_id: str, repo: Repo, tmp_path: Path, *words: str) -> Result:
    store, checkout, into = str(backend.scratch.root), str(repo.root), str(tmp_path / "opened")
    flags = ["--store", store, "--repo", checkout, "--into", into]
    return CliRunner().invoke(app, ["attempt", "open", run_id, "api", *words, *flags])


def test_the_check_that_failed_fails_again_in_the_image_with_the_status_it_recorded(
    run: tuple[Backend, str], repo: Repo, tmp_path: Path
) -> None:
    backend, run_id = run
    done = rerun(backend, run_id, repo, tmp_path, "1", "--run-check", "api-has-reach")
    assert done.exit_code == 1, done.output
    assert "check api-has-reach: failed, exit status 1" in done.output
    assert "the same as the recorded run" in done.output
    again = tmp_path / "opened" / ".relay-attempt" / "logs" / "api-has-reach.rerun.log"
    assert again.is_file()


def test_the_check_of_the_attempt_that_was_accepted_passes_in_the_image(
    run: tuple[Backend, str], repo: Repo, tmp_path: Path
) -> None:
    backend, run_id = run
    done = rerun(backend, run_id, repo, tmp_path, "2", "--run-check", "api-has-reach")
    assert done.exit_code == 0, done.output
    assert "check api-has-reach: passed, exit status 0" in done.output
    assert "the same as the recorded run" in done.output


def test_a_check_the_task_does_not_have_is_refused_before_anything_is_made(
    run: tuple[Backend, str], repo: Repo, tmp_path: Path
) -> None:
    backend, run_id = run
    done = rerun(backend, run_id, repo, tmp_path, "1", "--run-check", "no-such-check")
    assert done.exit_code == 1
    assert "has no check no-such-check" in done.output
    assert not (tmp_path / "opened").exists()

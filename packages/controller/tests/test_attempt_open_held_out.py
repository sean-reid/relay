"""A held-out check's files, command and output never reach an opened attempt."""

from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest
from api_cli_support import api_over, configure
from held_out_support import HIDDEN, SCRIPT, SECRET, submit_held_out
from idp_fixture import FakeIdp
from slice_support import Clock
from typer.testing import CliRunner

from api_server import access_token, call
from bundle_fixture import seam
from relay_cli.main import app
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker
from relay_controller.workspace import Workspace
from relay_domain.opening import OpenedAttempt
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from repo_fixture import Repo


def worker(workspace: Workspace) -> ScriptedWorker:
    return ScriptedWorker(SCRIPT, workspace.commit_all)


@pytest.fixture(params=["store", "api"])
def args(
    request: pytest.FixtureRequest,
    store: LocalStore,
    repo: Repo,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[str]]:
    run_id = submit_held_out(repo, store)
    carry(*seam(store), run_id, worker, clock, scripted=True)
    base = [run_id, "api", "1", "--repo", str(repo.root), "--into", str(tmp_path / "opened")]
    if request.param == "store":
        yield [*base, "--store", str(store.root)]
        return
    with ExitStack() as stack:
        idp = stack.enter_context(FakeIdp())
        url = stack.enter_context(api_over(file_backend(store.root), idp))
        configure(monkeypatch, idp, url, tmp_path / "auth", access_token(idp))
        yield base


def everything(directory: Path) -> bytes:
    return (
        b"".join(path.read_bytes() for path in sorted(directory.rglob("*")) if path.is_file())
        + "\n".join(
            path.relative_to(directory).as_posix() for path in directory.rglob("*")
        ).encode()
    )


def test_the_checkout_and_its_record_hold_nothing_of_the_held_out_check(
    args: list[str], tmp_path: Path
) -> None:
    done = CliRunner().invoke(app, ["attempt", "open", *args])
    assert done.exit_code == 0, done.output
    opened = tmp_path / "opened"
    assert "api-held-out: held out, not run here" in done.output
    assert "held-out check files are never written to the checkout" in done.output
    for path in opened.rglob("*"):
        if ".git" not in path.relative_to(opened).parts:
            assert path.name != Path(HIDDEN).name
    visible = everything(opened / ".relay-attempt") + (opened / "RELAY-ATTEMPT.md").read_bytes()
    assert SECRET.encode() not in visible
    kept = OpenedAttempt.model_validate_json((opened / ".relay-attempt/attempt.json").read_text())
    (record,) = [item for item in kept.attempt.checks if item.check_id == "api-held-out"]
    assert (record.argv, record.output, record.output_sha256) == ((), None, None)
    (definition,) = [item for item in kept.checks if item.id == "api-held-out"]
    assert definition.argv == ("held-out",)
    assert definition.feedback_pattern is None
    described = (opened / "RELAY-ATTEMPT.md").read_text()
    assert "api-held-out" in described
    assert "its files, command and output are not in this checkout" in described
    assert not (opened / ".relay-attempt" / "logs" / "api-held-out.log").exists()
    assert (opened / ".relay-attempt" / "logs" / "api-has-reach.log").is_file()


def test_a_held_out_check_cannot_be_asked_for(args: list[str], tmp_path: Path) -> None:
    done = CliRunner().invoke(app, ["attempt", "open", *args, "--run-check", "api-held-out"])
    assert done.exit_code == 1
    assert "holds out files" in done.output
    assert not (tmp_path / "opened").exists()


def test_the_api_serves_no_log_of_a_held_out_check(
    store: LocalStore, repo: Repo, clock: Clock
) -> None:
    run_id = submit_held_out(repo, store)
    carry(*seam(store), run_id, worker, clock, scripted=True)
    base = f"/runs/{run_id}/tasks/api/attempts/1/checks"
    with FakeIdp() as idp, api_over(file_backend(store.root), idp) as url:
        assert call(url, idp, "GET", f"{base}/api-has-reach/log").status_code == 200
        held = call(url, idp, "GET", f"{base}/api-held-out/log")
    assert held.status_code == 404
    assert held.json()["error"]["code"] == "no_log"
    kept = file_backend(store.root).bundles
    assert kept.fetch_log(run_id, "api-1", "api-held-out") is None

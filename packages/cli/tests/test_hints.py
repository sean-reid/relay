"""agentctl hint on the file store and against the real API application."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from idp_fixture import FakeIdp
from test_remote import cli, login
from test_remote import configured as configured
from test_remote_questions import BundleInputs
from typer.testing import CliRunner

from api_server import READ_ONLY, access_token, make_app, serve
from bundle_fixture import Bundle, submit_stored
from records_fixture import OWNER, make_task, move
from relay_cli.main import app
from relay_domain.hints import MAX_HINT
from relay_domain.states import TaskState
from relay_store.backend import Backend, file_backend

TASK = "rust-implementation"
TEXT = "the bug is in the lexer, not the parser"
AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path) -> Backend:
    return file_backend(tmp_path / "store")


@pytest.fixture
def run(store: Backend) -> str:
    sha = Bundle().store_in(store.inputs)
    return submit_stored(store.records, sha, "k", OWNER, AT).run.run_id  # type: ignore[arg-type]


@pytest.fixture
def api(store: Backend, idp: FakeIdp, tmp_path: Path) -> Iterator[str]:
    behind = replace(store, inputs=BundleInputs(Bundle(), tmp_path / "cache"))
    with serve(make_app(behind, idp)) as url:
        yield url


def local(store: Backend, *command: str) -> tuple[int, str]:
    done = CliRunner().invoke(app, [*command, "--store", str(store.records.root)])  # type: ignore[attr-defined]
    return done.exit_code, done.output


def finish(store: Backend, run: str, target: TaskState) -> None:
    record = move(store.records, make_task(store.records, run), TaskState.READY)
    move(store.records, move(store.records, record, TaskState.RUNNING), target)


def test_a_hint_goes_into_the_file_store_as_the_owner(store: Backend, run: str) -> None:
    code, output = local(store, "hint", run[:8], TASK, TEXT)
    assert code == 0, output
    (stored,) = store.records.hints(run)
    assert (
        output.strip()
        == f"hint {stored.hint_id} given to task {TASK}; its next attempt starts with it"
    )
    assert (stored.text, stored.given_by.kind.value, stored.delivered) == (TEXT, "owner", False)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("x" * (MAX_HINT + 1), "at most 1000 characters"),
        ("use ghp_" + "a1b2c3d4e5f6" * 3, "looks like a credential"),
        ("   ", "needs some text"),
    ],
)
def test_text_that_cannot_be_a_hint_is_refused_and_stores_nothing(
    store: Backend, run: str, text: str, said: str
) -> None:
    code, output = local(store, "hint", run, TASK, text)
    assert code == 1
    assert said in output
    assert store.records.hints(run) == ()


def test_a_finished_task_is_refused_with_the_reason(store: Backend, run: str) -> None:
    finish(store, run, TaskState.FAILED)
    code, output = local(store, "hint", run, TASK, TEXT)
    assert code == 1
    assert f"Task {TASK} is failed" in output
    assert store.records.hints(run) == ()


def test_a_task_the_run_does_not_have_is_refused(store: Backend, run: str) -> None:
    code, output = local(store, "hint", run, "nothing-here", TEXT)
    assert code == 1
    assert "has no task nothing-here" in output


def test_a_hint_through_the_api_is_stored_as_the_login(
    configured: str, store: Backend, run: str
) -> None:
    result = cli("hint", run[:8], TASK, TEXT)
    assert result.exit_code == 0, result.output
    (stored,) = store.records.hints(run)
    assert (stored.text, stored.given_by.kind.value) == (TEXT, "owner")
    assert stored.hint_id in result.output


def test_the_api_refusals_reach_the_terminal(configured: str, store: Backend, run: str) -> None:
    long = cli("hint", run, TASK, "y" * (MAX_HINT + 1))
    assert (long.exit_code, "at most 1000 characters" in long.output) == (1, True)
    finish(store, run, TaskState.CANCELLED)
    done = cli("hint", run, TASK, TEXT)
    assert (done.exit_code, f"Task {TASK} is cancelled" in done.output) == (1, True)
    assert store.records.hints(run) == ()


def test_a_read_only_login_cannot_give_a_hint(
    configured: str, store: Backend, run: str, idp: FakeIdp, auth_directory: Path
) -> None:
    login(idp, auth_directory, token=access_token(idp, READ_ONLY))
    assert cli("hint", run, TASK, TEXT).exit_code == 1
    assert store.records.hints(run) == ()


def test_no_login_gives_no_hint(
    configured: str, store: Backend, run: str, auth_directory: Path
) -> None:
    for entry in auth_directory.iterdir():
        entry.unlink()
    result = cli("hint", run, TASK, TEXT)
    assert result.exit_code == 1
    assert store.records.hints(run) == ()

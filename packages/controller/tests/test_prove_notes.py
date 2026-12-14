"""`relay-controller prove` proposes a note when the environment, not the check, is at fault."""

import contextlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from prove_support import prepared, replace

from relay_controller import prove_main
from relay_controller.checks import LOCAL
from relay_controller.deps_types import DependencyError
from relay_controller.main import main
from relay_controller.prove_runner import CONTAINER
from relay_domain.notes import NoteKind, NoteStatus, OriginKind
from relay_store.backend import file_backend
from repo_fixture import Repo

REPO = "OWNER/REPO"


def run_prove(directory: Path, store: Path, runner: str = "local") -> int:
    return main(["prove", str(directory), "--runner", runner, "--store", str(store)])


@pytest.fixture
def container_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the checks on this machine and report them as a container run, which needs Docker."""
    monkeypatch.setattr(prove_main, "runner_for", lambda *_: (LOCAL, CONTAINER))


def test_a_check_that_cannot_run_proposes_one_note(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str], container_named: None
) -> None:
    directory = prepared(
        repo, acceptance=lambda c: replace(c, "api-has-reach", argv=["relay-no-such-program"])
    )
    store = tmp_path / "store"

    assert run_prove(directory, store, CONTAINER) == 1
    (note,) = file_backend(store).notes.read(REPO).notes
    assert (note.status, note.kind, note.origin.kind) == (
        NoteStatus.PROPOSED,
        NoteKind.INFORM,
        OriginKind.PROVE,
    )
    assert note.origin.run_id is None
    assert note.text.startswith("Check api-has-reach could not run in shell@project: ")
    assert f"agentctl notes {REPO} accept {note.id}" in capsys.readouterr().err

    assert run_prove(directory, store, CONTAINER) == 1
    assert file_backend(store).notes.read(REPO).notes == (note,)
    assert "proposed note" not in capsys.readouterr().err


def test_a_check_that_fails_properly_proposes_nothing(
    repo: Repo, tmp_path: Path, container_named: None
) -> None:
    directory = prepared(repo)
    store = tmp_path / "store"
    assert run_prove(directory, store, CONTAINER) == 0
    assert file_backend(store).notes.read(REPO).notes == ()


class Refusing:
    """A runner whose dependency install refuses the lock."""

    isolated = False

    def prepare(self, cache: Path, say: object) -> object:
        @contextlib.contextmanager
        def refuse(source: object, names: object) -> Iterator[None]:
            raise DependencyError("uv.lock is out of date with pyproject.toml")
            yield

        return refuse


def test_an_environment_that_cannot_install_proposes_a_note(
    repo: Repo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = prepared(repo)
    store = tmp_path / "store"
    monkeypatch.setattr(prove_main, "runner_for", lambda *_: (Refusing(), CONTAINER))
    monkeypatch.setattr(prove_main, "cache_root", lambda: tmp_path / "cache")

    assert run_prove(directory, store, CONTAINER) == prove_main.BAD_LOCK

    (note,) = file_backend(store).notes.read(REPO).notes
    assert note.origin.kind is OriginKind.PROVE
    assert note.text == (
        "dependencies cannot be installed: uv.lock is out of date with pyproject.toml"
    )
    assert "proposed note" in capsys.readouterr().err


def test_a_store_that_cannot_be_written_does_not_change_what_prove_exits_with(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str], container_named: None
) -> None:
    directory = prepared(
        repo, acceptance=lambda c: replace(c, "api-has-reach", argv=["relay-no-such-program"])
    )
    store = tmp_path / "store"
    (store / "repos" / "owner__repo").mkdir(parents=True)
    (store / "repos" / "owner__repo" / "notes.json").write_text("{x")

    assert run_prove(directory, store, CONTAINER) == 1
    assert "is damaged" in capsys.readouterr().err


def test_the_local_runner_proposes_nothing_however_a_check_fails(
    repo: Repo, tmp_path: Path
) -> None:
    directory = prepared(
        repo, acceptance=lambda c: replace(c, "api-has-reach", argv=["relay-no-such-program"])
    )
    store = tmp_path / "store"
    assert run_prove(directory, store) == 1
    assert file_backend(store).notes.read(REPO).notes == ()

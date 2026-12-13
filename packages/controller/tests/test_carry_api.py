"""prepare --from-run against an earlier run read through the API, over both stores, and the run
that carries from it."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from carry_support import WITHOUT_GUIDE, Clock, first, record_of, states, work
from carry_support import backend as backend
from control_support import playing
from idp_fixture import CLIENT_ID, FakeIdp
from local_api import local_app
from slice_support import GOOD, prepare_slice, submit_slice_to
from typer.testing import CliRunner

from api_server import access_token, make_app, serve
from relay_cli.auth import Tokens
from relay_cli.carry import CarryFrom
from relay_cli.main import app
from relay_cli.remote import ApiClient
from relay_cli.tokenstore import FileStore
from relay_domain.carry import CARRY_FILE, CarryRecord
from relay_domain.loading import load_json
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend
from relay_store.local import LocalStore
from repo_fixture import Repo


@contextmanager
def api_over(backend: Backend, idp: FakeIdp) -> Iterator[str]:
    records = backend.records
    served = (
        local_app(backend, records, idp)
        if isinstance(records, LocalStore)
        else make_app(backend, idp)
    )
    with serve(served) as url:
        yield url


def moved(repo: Repo) -> None:
    repo.write("README.md", "# demo\n\nmore\n")
    repo.commit("move the source")


def test_prepare_through_the_api_carries_what_the_store_would_and_the_run_finishes(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    moved(repo)
    with FakeIdp() as idp, api_over(backend, idp) as url:
        client = ApiClient(url, lambda: access_token(idp))
        directory, _ = prepare_slice(repo, carry_from=CarryFrom(earlier[:8], client=client))
        through_api = CarryRecord.model_validate(
            load_json((directory / CARRY_FILE).read_text("utf-8"))
        )
    run_id = submit_slice_to(
        repo, backend.records, backend.inputs, carry_from=CarryFrom(earlier, backend)
    )
    through_store = record_of(backend, run_id)
    assert through_api == through_store
    assert [item.id for item in through_api.carried] == ["api", "cli"]
    assert {item.id: item.reason for item in through_api.open} == {
        "guide": f"it was failed in run {earlier}"
    }

    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, GOOD))
    assert seen == ["guide-1"]
    assert done.state is RunState.PUBLISHING


def test_a_commit_that_no_longer_merges_is_carried_through_the_api_and_reopens_at_the_start(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    repo.write("src/api.txt", "another line\n")
    repo.commit("edit the same file")
    with FakeIdp() as idp, api_over(backend, idp) as url:
        client = ApiClient(url, lambda: access_token(idp))
        run_id = submit_slice_to(
            repo, backend.records, backend.inputs, carry_from=CarryFrom(earlier, client=client)
        )

    assert [item.id for item in record_of(backend, run_id).carried] == ["api", "cli", "guide"]
    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, GOOD))
    assert seen == ["api-1", "guide-1"]
    assert done.state is RunState.PUBLISHING
    assert states(backend, run_id) == dict.fromkeys(("api", "cli", "guide"), TaskState.ACCEPTED)


def test_the_command_reads_the_earlier_run_through_the_api_when_one_is_configured(
    backend: Backend,
    repo: Repo,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    directory, _ = prepare_slice(repo)
    with FakeIdp() as idp, api_over(backend, idp) as url:
        for name, value in (
            ("RELAY_API_URL", url),
            ("RELAY_AUTH_URL", idp.url),
            ("RELAY_AUTH_ISSUER", idp.issuer),
            ("RELAY_CLI_CLIENT_ID", CLIENT_ID),
            ("RELAY_AUTH_DIR", str(tmp_path / "auth")),
        ):
            monkeypatch.setenv(name, value)
        tokens = Tokens(
            access_token=access_token(idp),
            refresh_token=None,
            expires_at=time.time() + 3600,
            email="owner@example.com",
            sub="owner",
        )
        FileStore(tmp_path / "auth").set(CLIENT_ID, tokens.dump())
        done = CliRunner().invoke(
            app, ["prepare", str(directory), "--repo", str(repo.root), "--from-run", earlier]
        )
    assert done.exit_code == 0, done.output
    assert "checked when the run starts" in done.output
    carried = CarryRecord.model_validate(load_json((directory / CARRY_FILE).read_text("utf-8")))
    assert [item.id for item in carried.carried] == ["api", "cli"]

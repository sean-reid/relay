"""prepare --from-run against an earlier run read through the API, over both stores, and the run
that carries from it."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from carry_support import WITHOUT_GUIDE, Clock, first, record_of, remove_bundle, states, work
from carry_support import backend as backend
from control_support import playing
from idp_fixture import CLIENT_ID, FakeIdp
from local_api import local_app
from slice_support import GOOD, metered, prepare_slice, submit_slice_to
from typer.testing import CliRunner, Result

from api_server import access_token, make_app, serve
from relay_cli.auth import Tokens
from relay_cli.carry import CarryFrom
from relay_cli.main import app
from relay_cli.remote import ApiClient
from relay_cli.review import build
from relay_cli.review_text import render
from relay_cli.tokenstore import FileStore
from relay_domain.carry import CARRY_FILE, UNTRIED, CarryRecord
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


def dear(run: dict[str, Any]) -> None:
    """Three tasks of $10, so the whole run is over the $25 line and two of them are not."""
    for task in run["tasks"]:
        task["model_budget_usd"] = "10.00"
    run["budget"].update(total_usd="33.00", model_usd="31.00")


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
    assert through_api.merge_untried
    assert through_api.schema_version == "1.1"
    assert not through_store.merge_untried
    assert through_api.model_copy(update={"schema_version": "1.0", "merge_untried": False}) == (
        through_store
    )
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


def configure(
    monkeypatch: pytest.MonkeyPatch, idp: FakeIdp, url: str, auth: Path, token: str
) -> None:
    for name, value in (
        ("RELAY_API_URL", url),
        ("RELAY_AUTH_URL", idp.url),
        ("RELAY_AUTH_ISSUER", idp.issuer),
        ("RELAY_CLI_CLIENT_ID", CLIENT_ID),
        ("RELAY_AUTH_DIR", str(auth)),
    ):
        monkeypatch.setenv(name, value)
    tokens = Tokens(
        access_token=token,
        refresh_token=None,
        expires_at=time.time() + 3600,
        email="owner@example.com",
        sub="owner",
    )
    FileStore(auth).set(CLIENT_ID, tokens.dump())


def prepare_from(directory: Path, repo: Repo, earlier: str) -> Result:
    return CliRunner().invoke(
        app, ["prepare", str(directory), "--repo", str(repo.root), "--from-run", earlier]
    )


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
        configure(monkeypatch, idp, url, tmp_path / "auth", access_token(idp))
        done = prepare_from(directory, repo, earlier)
        shown = render(build(directory, repo.root))
    assert done.exit_code == 0, done.output
    assert UNTRIED in done.output
    carried = CarryRecord.model_validate(load_json((directory / CARRY_FILE).read_text("utf-8")))
    assert [item.id for item in carried.carried] == ["api", "cli"]
    assert carried.merge_untried
    block, money = shown.split("MONEY")
    assert UNTRIED.split(";")[0] in " ".join(block.split())
    assert UNTRIED.split(";")[0] in " ".join(money.split("PUBLICATION")[0].split())


def test_a_login_the_api_does_not_accept_says_to_log_in_and_is_not_an_unknown_run(
    backend: Backend,
    repo: Repo,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    directory, _ = prepare_slice(repo)
    with FakeIdp() as idp, api_over(backend, idp) as url:
        configure(monkeypatch, idp, url, tmp_path / "auth", "not-a-token")
        done = prepare_from(directory, repo, earlier)
    assert done.exit_code == 1
    assert "run agentctl login" in done.output
    assert "problem:" not in done.output


def test_a_run_the_api_does_not_have_is_a_problem_with_the_handoff(
    backend: Backend,
    repo: Repo,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory, _ = prepare_slice(repo)
    with FakeIdp() as idp, api_over(backend, idp) as url:
        configure(monkeypatch, idp, url, tmp_path / "auth", access_token(idp))
        done = prepare_from(directory, repo, "00000000-aaaa-4bbb-8ccc-eeeeeeeeeeee")
    assert done.exit_code == 1
    assert "problem: --from-run 00000000-aaaa-4bbb-8ccc-eeeeeeeeeeee" in done.output


def test_a_cloud_environment_with_no_api_url_and_no_store_is_refused(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, _ = prepare_slice(repo)
    monkeypatch.delenv("RELAY_STORE", raising=False)
    monkeypatch.delenv("RELAY_API_URL", raising=False)
    monkeypatch.setenv("RELAY_TABLE_NAME", "table")
    done = prepare_from(directory, repo, "00000000-aaaa-4bbb-8ccc-eeeeeeeeeeee")
    assert done.exit_code == 2
    assert "set an API URL or pass --store" in done.output


def test_carried_tasks_that_reopen_past_the_approval_line_hold_the_run_for_an_answer(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs, dear)
    work(backend, run_id, clock, metered(backend.evidence))
    with FakeIdp() as idp, api_over(backend, idp) as url:
        client = ApiClient(url, lambda: access_token(idp))
        carrying = submit_slice_to(
            repo,
            backend.records,
            backend.inputs,
            dear,
            carry_from=CarryFrom(run_id, client=client),
        )
    assert record_of(backend, carrying).merge_untried
    remove_bundle(backend, run_id, "api")
    remove_bundle(backend, run_id, "cli")

    seen: list[str] = []
    held = work(backend, carrying, clock, playing(seen, GOOD))

    assert held.state is RunState.NEEDS_INPUT
    assert seen == []
    (asked,) = backend.records.questions(carrying)
    assert "from $3.00 to $33.00, over the $25 approval line" in asked.text

"""agentctl estimate --advice against the real API and its pass-chance route, with the routing
service played by the local wire fake, and what review prints from the file it writes."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from advice_fixture import KEY, advisor, ssm
from idp_fixture import FakeIdp
from local_api import local_api
from test_estimate import agentctl
from test_review import make, prepare, slice_repo

from api_server import access_token
from fake_jev import FakeJev
from relay_api.pass_chance import FLAG, PassChance, make_pass_chance
from relay_cli import main
from relay_cli.remote import ApiClient
from relay_domain.estimate import ESTIMATE_FILE, EstimateRecord
from repo_fixture import Repo


@pytest.fixture
def jev() -> Iterator[FakeJev]:
    fake = FakeJev()
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def prepared(repo: Repo, tmp_path: Path) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    return out


def through(monkeypatch: pytest.MonkeyPatch, api: str, idp: FakeIdp) -> None:
    client = ApiClient(api, lambda: access_token(idp))
    monkeypatch.setattr(main, "client_for", lambda *_: client)


def estimate_advice(prepared: Path) -> tuple[int, str]:
    return agentctl("estimate", str(prepared), "--advice")


def test_the_chance_asked_of_the_route_is_written_and_review_prints_it_with_its_source(
    monkeypatch: pytest.MonkeyPatch,
    repo: Repo,
    prepared: Path,
    tmp_path: Path,
    idp: FakeIdp,
    jev: FakeJev,
) -> None:
    client, _ = ssm(KEY)
    asking = advisor(jev, client)
    chances = make_pass_chance({FLAG: "1"}, asking)
    with local_api(tmp_path / "store", idp, pass_chance=chances) as (api, _, _):
        through(monkeypatch, api, idp)
        code, output = estimate_advice(prepared)
        assert code == 0, output
        written = EstimateRecord.model_validate_json((prepared / ESTIMATE_FILE).read_bytes())
        prepare(repo, prepared)
        again = estimate_advice(prepared)
        prepare(repo, prepared)
    assert again[0] == 0
    assert len(jev.requests) == 1
    assert written.advice is not None
    assert written.advice.model == "jev-1.14.0"
    assert {task.id: task.pass_chance for task in written.tasks} == {
        "api": 0.8,
        "cli": 0.8,
        "guide": None,
    }
    code, output = agentctl("review", str(prepared))
    assert code == 0, output
    money = " ".join(output.split("MONEY")[1].split("PUBLICATION")[0].split())
    assert (
        "task api: no history (0 of 5 past tasks of this tier and kind in the last 0 runs); 80% chance of passing"
        in money
    )
    assert (
        "task guide: no history (0 of 5 past tasks of this tier and kind in the last 0 runs) Chances"
        in money
    )
    assert "Chances of passing are estimates from jev-1.14.0, asked" in money
    data = json.loads(agentctl("review", str(prepared), "--json")[1])
    shown = data["money"]["estimate"]
    assert shown["advice"]["model"] == "jev-1.14.0"
    assert [task["pass_chance"] for task in shown["tasks"]] == [0.8, 0.8, None]


def test_a_repository_off_the_list_writes_the_cost_estimate_and_says_why_there_is_no_chance(
    monkeypatch: pytest.MonkeyPatch,
    repo: Repo,
    prepared: Path,
    tmp_path: Path,
    idp: FakeIdp,
    jev: FakeJev,
) -> None:
    client, _ = ssm(KEY)
    chances = make_pass_chance({FLAG: "1"}, advisor(jev, client, repositories=("some/other",)))
    with local_api(tmp_path / "store", idp, pass_chance=chances) as (api, _, _):
        through(monkeypatch, api, idp)
        code, output = estimate_advice(prepared)
        written = EstimateRecord.model_validate_json((prepared / ESTIMATE_FILE).read_bytes())
        prepare(repo, prepared)
        review = " ".join(agentctl("review", str(prepared))[1].split())
    assert code == 0, output
    assert "no pass chances: not asked: the repository is not on the list" in output
    assert written.advice is None
    assert written.advice_note is not None
    assert jev.requests == []
    assert "No chance of passing: not asked: the repository is not on the list." in review


def test_a_deployment_with_the_route_off_is_refused_and_nothing_is_written(
    monkeypatch: pytest.MonkeyPatch, prepared: Path, tmp_path: Path, idp: FakeIdp
) -> None:
    with local_api(tmp_path / "store", idp) as (api, _, _):
        through(monkeypatch, api, idp)
        code, output = estimate_advice(prepared)
    assert code != 0
    assert "not turned on" in output
    assert not (prepared / ESTIMATE_FILE).exists()


def test_advice_needs_the_api_and_not_a_store(prepared: Path, tmp_path: Path) -> None:
    code, output = agentctl("estimate", str(prepared), "--advice", "--store", str(tmp_path / "s"))
    assert code == 2
    assert "--advice asks the API" in output
    assert not (prepared / ESTIMATE_FILE).exists()


def test_an_owner_past_the_daily_limit_is_told_when_it_resets_and_nothing_is_written(
    monkeypatch: pytest.MonkeyPatch, prepared: Path, tmp_path: Path, idp: FakeIdp, jev: FakeJev
) -> None:
    client, _ = ssm(KEY)
    chances = PassChance(advisor(jev, client), daily_limit=0)
    with local_api(tmp_path / "store", idp, pass_chance=chances) as (api, _, _):
        through(monkeypatch, api, idp)
        code, output = estimate_advice(prepared)
    assert code != 0
    assert "resets at" in output
    assert not (prepared / ESTIMATE_FILE).exists()
    assert jev.requests == []

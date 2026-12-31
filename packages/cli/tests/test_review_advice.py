"""What the review screen says about the classification service, with the install's setting read
from the real API by agentctl estimate."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from advice_fixture import KEY, advisor, ssm
from idp_fixture import FakeIdp
from local_api import local_api
from test_estimate import agentctl
from test_estimate_advice import through
from test_review import make, prepare, slice_repo
from test_review_destination import SETTINGS, shell

from fake_jev import FakeJev
from relay_domain.estimate import ESTIMATE_FILE
from repo_fixture import Repo

WILL = "goals and writable paths are sent to the classification service when you submit"
MAY = "may be sent to the classification service, depending on the install's settings"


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


def review(prepared: Path, *flags: str, **env: str) -> str:
    """The screen on one line, as a shell that submits to the cloud API renders it."""
    _, output = shell("review", str(prepared), *flags, **(env or SETTINGS))
    assert "YOU ARE AGREEING TO" in output, output
    return " ".join(output.split())


def estimate_through(
    monkeypatch: pytest.MonkeyPatch,
    repo: Repo,
    prepared: Path,
    tmp_path: Path,
    idp: FakeIdp,
    jev: FakeJev,
    repositories: tuple[str, ...],
) -> str:
    asking = advisor(jev, ssm(KEY)[0], repositories=repositories)
    with (
        local_api(tmp_path / "api", idp, advisor=asking) as (api, _, _),
        monkeypatch.context() as to,
    ):
        through(to, api, idp)
        code, output = agentctl("estimate", str(prepared))
    assert code == 0, output
    prepare(repo, prepared)
    return str(api)


def repository_of(prepared: Path) -> str:
    _, output = shell("review", str(prepared), "--json")
    return str(json.loads(output)["where"]["repository"])


@pytest.mark.parametrize("asked", [True, False], ids=["sent", "not sent"])
def test_the_screen_says_what_the_api_said(
    monkeypatch: pytest.MonkeyPatch,
    repo: Repo,
    prepared: Path,
    tmp_path: Path,
    idp: FakeIdp,
    jev: FakeJev,
    asked: bool,
) -> None:
    listed = (repository_of(prepared).lower(),) if asked else ()
    api = estimate_through(monkeypatch, repo, prepared, tmp_path, idp, jev, listed)
    screen = review(prepared, **{**SETTINGS, "RELAY_API_URL": api})
    agreeing = screen.split("YOU ARE AGREEING TO")[1]
    assert (WILL in agreeing) is asked
    assert MAY not in screen
    assert ("classification service" in screen) is asked
    assert ("ADVICE" in screen) is asked
    assert jev.requests == []


def test_what_one_install_said_is_not_claimed_of_another(
    monkeypatch: pytest.MonkeyPatch,
    repo: Repo,
    prepared: Path,
    tmp_path: Path,
    idp: FakeIdp,
    jev: FakeJev,
) -> None:
    estimate_through(monkeypatch, repo, prepared, tmp_path, idp, jev, ())
    assert MAY in review(prepared)


def test_without_the_setting_the_screen_claims_neither_way(prepared: Path) -> None:
    screen = review(prepared)
    assert MAY in screen.split("YOU ARE AGREEING TO")[1]
    assert WILL not in screen


def test_a_local_store_sends_nothing_and_says_nothing(prepared: Path, tmp_path: Path) -> None:
    store = str(tmp_path / "store")
    screen = review(prepared, "--store", store, RELAY_STORE=store)
    assert "classification service" not in screen


def test_an_estimate_from_a_store_leaves_the_setting_unsaid(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    code, output = agentctl("estimate", str(prepared), "--store", str(tmp_path / "store"))
    assert code == 0, output
    assert "advice_sends" not in (prepared / ESTIMATE_FILE).read_text()
    prepare(repo, prepared)
    assert MAY in review(prepared)

"""Review and submit say when relay may not publish to the handoff's repository yet."""

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from idp_fixture import FakeIdp
from local_api import local_api
from test_estimate import agentctl
from test_review import make, prepare, slice_repo
from test_review_destination import CLIENT, SETTINGS, command_of, shell, sign_in

import relay_cli.main as main
import relay_cli.remote_submit as remote_submit
from api_server import access_token
from relay_cli.auth import LoginRequiredError
from relay_cli.remote import ApiClient, RemoteError
from relay_cli.submit import GateError
from relay_cli.tokenstore import FileStore
from repo_fixture import Repo

REFUSAL = "relay can't publish to OWNER/REPO yet"
UNCHECKED = "couldn't check whether relay may publish to OWNER/REPO"
LISTS: dict[str, Callable[[], frozenset[str] | None] | None] = {
    "none configured": None,
    "unlisted": lambda: frozenset({"OWNER/OTHER"}),
    "listed": lambda: frozenset({"OWNER/REPO"}),
    "unreadable": lambda: None,
}


class UploadReachedError(Exception):
    pass


class Client(ApiClient):
    """Real requests for what the API reads; stops where the upload would begin."""

    def json(self, method: str, path: str, **options: Any) -> Any:
        if method == "POST":
            raise UploadReachedError(path)
        return super().json(method, path, **options)


@pytest.fixture
def prepared(repo: Repo, tmp_path: Path) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    return out


@contextmanager
def cloud(tmp_path: Path, idp: FakeIdp, listing: str) -> Iterator[Client]:
    with local_api(tmp_path / "api", idp, repositories=LISTS[listing]) as (url, _, _):
        yield Client(url, lambda: access_token(idp))


def review(
    monkeypatch: pytest.MonkeyPatch, client: Client, prepared: Path, tmp_path: Path, *flags: str
) -> tuple[int, str]:
    logins = tmp_path / "logins"
    sign_in(logins)
    monkeypatch.setattr(main, "client_for", lambda *_: client)
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    return shell("review", str(prepared), *flags, **env)


def test_review_warns_of_an_unlisted_repository_and_prints_the_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, idp: FakeIdp, prepared: Path
) -> None:
    with cloud(tmp_path, idp, "unlisted") as client:
        code, output = review(monkeypatch, client, prepared, tmp_path)
        data = json.loads(review(monkeypatch, client, prepared, tmp_path, "--json")[1])
    flat = " ".join(output.split())
    assert code == 1, output
    assert REFUSAL in flat
    assert "--github-allow OWNER/REPO" in flat
    assert "submit needs --publish-later" in flat
    assert "--publish-later" in command_of(output)
    assert (data["status"], data["agreeing"]["settle"]) == (
        "cannot_publish_yet",
        ["publish_later"],
    )


@pytest.mark.parametrize("listing", ["listed", "unreadable", "none configured"])
def test_review_asks_for_no_flag_when_listed_or_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    idp: FakeIdp,
    prepared: Path,
    listing: str,
) -> None:
    with cloud(tmp_path, idp, listing) as client:
        code, output = review(monkeypatch, client, prepared, tmp_path)
    flat = " ".join(output.split())
    assert code == 0, output
    assert REFUSAL not in flat
    assert "--publish-later" not in output
    assert (UNCHECKED in flat) is (listing == "unreadable")


def test_a_list_that_spells_the_repository_otherwise_says_which_spelling(
    tmp_path: Path, idp: FakeIdp, prepared: Path
) -> None:
    def listed() -> frozenset[str]:
        return frozenset({"Owner/Repo"})

    with local_api(tmp_path / "api", idp, repositories=listed) as (url, _, _):
        client = Client(url, lambda: access_token(idp))
        with pytest.raises(GateError) as raised:
            remote_submit.submit(client, prepared)
    (problem,) = raised.value.problems
    assert "its list spells it Owner/Repo" in problem
    assert "--github-allow" not in problem


def test_a_login_the_question_finds_refused_is_shown_as_needing_sign_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prepared: Path
) -> None:
    logins = tmp_path / "logins"
    sign_in(logins, expires_at=time.time() - 5, refresh_token="refresh-value")

    def refused() -> str:
        FileStore(logins).delete(CLIENT)
        raise LoginRequiredError("the login was refused")

    client = ApiClient("http://127.0.0.1:1", refused)
    monkeypatch.setattr(main, "client_for", lambda *_: client)
    env = SETTINGS | {"RELAY_AUTH_DIR": str(logins)}
    code, output = shell("review", str(prepared), "--json", **env)
    assert code == 1, output
    assert json.loads(output)["status"] == "cannot_authenticate"


def test_a_local_store_is_not_checked(tmp_path: Path, prepared: Path) -> None:
    code, output = shell("review", str(prepared), "--store", str(tmp_path / "store"), **SETTINGS)
    assert code == 0, output
    assert "publish to OWNER/REPO" not in " ".join(output.split())


def test_submit_refuses_an_unlisted_repository_before_uploading(
    tmp_path: Path, idp: FakeIdp, prepared: Path
) -> None:
    with cloud(tmp_path, idp, "unlisted") as client, pytest.raises(GateError) as raised:
        remote_submit.submit(client, prepared)
    (problem,) = raised.value.problems
    assert problem.startswith(REFUSAL)
    assert "cloud finish --github-allow OWNER/REPO" in problem
    assert problem.endswith("Pass --publish-later to submit it now.")


@pytest.mark.parametrize(
    ("listing", "later", "warned"),
    [
        ("unlisted", True, False),
        ("listed", False, False),
        ("unreadable", False, True),
        ("none configured", False, False),
    ],
)
def test_submit_goes_on_to_upload(
    tmp_path: Path, idp: FakeIdp, prepared: Path, listing: str, later: bool, warned: bool
) -> None:
    said: list[str] = []
    with cloud(tmp_path, idp, listing) as client, pytest.raises(UploadReachedError):
        remote_submit.submit(client, prepared, publish_later=later, warn=said.append)
    assert said == ([UNCHECKED] if warned else [])


@pytest.mark.parametrize("status", [0, 404, 500, 503])
def test_an_api_that_cannot_answer_does_not_block_a_submit(prepared: Path, status: int) -> None:
    class Failing(ApiClient):
        def json(self, method: str, path: str, **options: Any) -> Any:
            if path == "/runs/lookup":
                raise RemoteError(404, "unknown_run", "none")
            if path == "/repositories/publishing":
                raise RemoteError(status, "failed", "no answer")
            raise UploadReachedError(path)

    said: list[str] = []
    with pytest.raises(UploadReachedError):
        remote_submit.submit(Failing("http://127.0.0.1:1", lambda: "x"), prepared, warn=said.append)
    assert said == [UNCHECKED]


def test_the_command_takes_the_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, idp: FakeIdp, prepared: Path
) -> None:
    with cloud(tmp_path, idp, "unlisted") as client:
        monkeypatch.setattr(main, "client_for", lambda *_: client)
        code, output = agentctl("submit", str(prepared))
        assert code == 1, output
        assert REFUSAL in output
        assert "nothing was queued" in output
        with pytest.raises(UploadReachedError):
            main.app(["submit", str(prepared), "--publish-later"], standalone_mode=False)

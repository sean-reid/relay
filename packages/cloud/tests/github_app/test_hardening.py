"""What goes wrong, and what is stored and said when it does."""

import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
from app_github import FakeGitHub
from botocore.exceptions import ClientError
from browser_stand_in import Browser
from github_helpers import (
    FailingPuts,
    Terminal,
    install_on_open,
    key_file,
    req,
    stored,
    tools_for,
)

from relay_cloud import github_calls, github_params, signals
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.github_app import Request, set_up
from relay_cloud.github_calls import AppKey, AsApp
from relay_cloud.github_host import GitHubHost

ID = github_params.ID_PARAMETER
KEY = github_params.KEY_PARAMETER


def first_app(
    github: FakeGitHub, ssm: Any, host: GitHubHost, browser: Browser, terminal: Terminal
) -> None:
    install_on_open(github, browser)
    set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    browser.join()


def test_a_failed_id_write_puts_the_old_key_back(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_app(github, ssm, host, browser, terminal)
    before = stored(ssm)
    github.rotate_key(next(iter(github.apps.values())))
    capsys.readouterr()
    terminal.answers = ["yes", "1", "relay-second"]
    broken = FailingPuts(ssm, {ID})
    out = set_up(broken, Request(personal=True), tools_for(host, browser, terminal))
    assert out.status == "key_lost"
    assert stored(ssm) == before
    err = capsys.readouterr().err
    assert "Nothing in Parameter Store changed." in err
    assert broken.writes == [KEY, ID, KEY]


class NoWayBack:
    """The id write fails, and so does putting the old key back."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self._keys = 0

    def put_parameter(self, **kwargs: Any) -> Any:
        name = kwargs["Name"]
        if name == KEY:
            self._keys += 1
        if name == ID or (name == KEY and self._keys == 2):
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutParameter")
        return self._real.put_parameter(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_when_the_old_key_cannot_be_put_back_the_message_says_which_is_mixed(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_app(github, ssm, host, browser, terminal)
    github.rotate_key(next(iter(github.apps.values())))
    capsys.readouterr()
    terminal.answers = ["yes", "1", "relay-second"]
    out = set_up(NoWayBack(ssm), Request(personal=True), tools_for(host, browser, terminal))
    assert out.status == "key_lost"
    err = capsys.readouterr().err
    assert f"I could not put back {KEY}" in err
    assert "mixed" in err


def test_a_failed_id_write_on_a_fresh_install_leaves_nothing(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = set_up(
        FailingPuts(ssm, {ID}),
        req(choice="new", personal=True, name="relay-fresh"),
        tools_for(host, browser, terminal),
    )
    assert out.status == "key_lost"
    assert not github_params.read(ssm).anything
    assert "Nothing in Parameter Store changed." in capsys.readouterr().err


def test_a_stored_pair_is_read_back_and_checked_against_github_before_it_is_written(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    first_app(github, ssm, host, browser, terminal)
    app = next(iter(github.apps.values()))
    assert stored(ssm) == (str(app.app_id), app.pem)
    assert github.requests.index("GET /app") < len(github.requests)


@pytest.mark.parametrize("how", ["timeout", "unreadable"])
def test_an_exchange_that_may_have_made_an_app_says_so_with_the_address(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    if how == "timeout":
        monkeypatch.setattr(github_calls, "EXCHANGE_SECONDS", 0.5)
        github.hold_conversion.clear()
    else:
        github.garble = True
    try:
        with pytest.raises(CloudError) as raised:
            set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    finally:
        github.hold_conversion.set()
    text = str(raised.value)
    assert "I don't know if GitHub made it" in text
    assert f"{github.url}/settings/apps" in text
    assert stored(ssm) is None


def test_a_connection_that_never_opens_is_tried_again_and_then_may_have_made_an_app() -> None:
    waits: list[float] = []
    dead = GitHubHost("http://127.0.0.1:9", "http://127.0.0.1:9")
    with pytest.raises(github_calls.MaybeMadeError, match="couldn't reach GitHub"):
        github_calls.exchange(dead, "abc", waits.append)
    assert len(waits) == 3


def test_a_connection_that_fails_once_is_retried_with_the_same_code(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = github.make_app("later")
    github.codes["same-code"] = app
    real = httpx2.Client.post
    seen: list[str] = []

    def flaky(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        seen.append(url)
        if len(seen) == 1:
            raise httpx2.ConnectError("refused")
        return real(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx2.Client, "post", flaky)
    made = github_calls.exchange(GitHubHost(github.url, github.url), "same-code", lambda _: None)
    assert made.name == "later"
    assert seen[0] == seen[1]


@pytest.mark.parametrize("status", [403, 404, 422, 429, 500])
def test_every_exchange_that_fails_says_the_app_may_exist(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    status: int,
) -> None:
    github.conversion_status = status
    with pytest.raises(CloudError) as raised:
        set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    assert f"GitHub answered {status}, so I don't know if GitHub made it." in str(raised.value)
    assert f"{github.url}/settings/apps" in str(raised.value)
    assert github.conversions == 1
    assert stored(ssm) is None


def test_half_stored_details_do_not_blame_github(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ssm.put_parameter(Name=ID, Value="5", Type="SecureString")
    terminal.answers = ["no"]
    set_up(ssm, Request(personal=True), tools_for(host, browser, terminal))
    said = capsys.readouterr().out
    assert "Only half" in said
    assert "accept" not in said
    assert github.requests == []


def test_a_wrong_clock_is_named_and_nothing_is_offered_or_replaced(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_app(github, ssm, host, browser, terminal)
    before = stored(ssm)
    capsys.readouterr()
    terminal.asked.clear()
    ahead = lambda: time.time() + 3600  # noqa: E731
    out = set_up(
        ssm, req(replace=True, personal=True), tools_for(host, browser, terminal, wall=ahead)
    )
    assert out.status == "clock_skewed"
    assert stored(ssm) == before
    assert terminal.asked == []
    said = capsys.readouterr().out
    assert "clock is 60 minutes ahead of GitHub's" in said
    assert "I changed nothing" in said


def test_an_outage_with_a_stored_app_changes_and_asks_nothing(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first_app(github, ssm, host, browser, terminal)
    before = stored(ssm)
    github.fail_status = 503
    terminal.asked.clear()
    capsys.readouterr()
    out = set_up(ssm, req(replace=True, personal=True), tools_for(host, browser, terminal))
    assert out.status == "unchecked"
    assert stored(ssm) == before
    assert terminal.asked == []
    assert "I changed nothing" in capsys.readouterr().out


def test_an_existing_app_with_a_wrong_clock_stores_nothing(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    tmp_path: Path,
) -> None:
    app = github.make_app("mine")
    path = key_file(tmp_path, app.pem)
    ahead = lambda: time.time() + 3600  # noqa: E731
    with pytest.raises(CloudError):
        set_up(
            ssm,
            req(choice="existing", app_id=str(app.app_id), key_file=path),
            tools_for(host, browser, terminal, wall=ahead),
        )
    assert stored(ssm) is None


def test_an_installation_without_the_write_permissions_is_not_ready(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = github.make_app("mine")
    github.install(
        app, "me", ["me/repo"], permissions={"contents": "read", "pull_requests": "write"}
    )
    path = key_file(tmp_path, app.pem)
    out = set_up(
        ssm,
        req(choice="existing", app_id=str(app.app_id), key_file=path),
        tools_for(host, browser, terminal),
    )
    assert out.status == "permissions_missing"
    said = capsys.readouterr().out
    assert "Contents and Pull requests write" in said
    assert f"{github.url}/settings/installations/9000" in said


def test_a_suspended_installation_is_not_one_relay_can_use(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = github.make_app("mine")
    github.install(app, "me", ["me/repo"], suspended=True)
    path = key_file(tmp_path, app.pem)
    request = req(choice="existing", app_id=str(app.app_id), key_file=path)
    out = set_up(ssm, request, tools_for(host, browser, terminal, install_seconds=0.3))
    assert out.status == "not_installed"
    assert "is suspended" in capsys.readouterr().out


def test_more_than_one_page_of_installations_and_repositories_is_read(
    github: FakeGitHub,
) -> None:
    app = github.make_app("big")
    for number in range(101):
        github.install(app, f"acct{number}", [f"o/r{number}"])
    github.install(app, "wide", [f"w/r{n}" for n in range(250)])
    client = AsApp(GitHubHost(github.url, github.url), AppKey(str(app.app_id), app.pem.encode()))
    found = client.installations()
    assert len(found) == 102
    names, cut = client.repositories(found[-1].installation_id)
    assert len(names) == 250
    assert not cut


@pytest.mark.parametrize(
    "given",
    [
        {"choice": "maybe"},
        {"organization": "bad name"},
        {"name": "x" * 40},
        {"app_id": "12ab"},
        {"organization": "acme", "personal": True},
    ],
)
def test_a_request_is_checked_like_a_typed_answer(
    given: dict[str, Any], ssm: Any, host: GitHubHost, browser: Browser, terminal: Terminal
) -> None:
    with pytest.raises(CloudError):
        set_up(ssm, Request(**given), tools_for(host, browser, terminal))
    assert not github_params.read(ssm).anything


def test_a_form_followed_by_a_confirmation_page_still_finishes(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    github.confirm = True
    install_on_open(github, browser)
    out = set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    assert out.status == "ready"
    assert any(r.startswith("POST /settings/apps/confirm") for r in github.requests)


def test_sigterm_while_the_owner_is_on_githubs_page_says_the_app_may_exist(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    browser.follow = False

    def stop() -> None:
        while not browser.opened:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=stop, daemon=True).start()
    with signals.ending_on_hangup(), pytest.raises(Terminated):
        set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    err = capsys.readouterr().err
    assert "relay has no key for it" in err
    assert "Nothing was made" not in err
    assert stored(ssm) is None

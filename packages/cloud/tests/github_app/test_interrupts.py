"""A signal never cuts the pair of writes in two, and GitHub checks the pair before anything is
replaced."""

import _thread
import os
import signal
from pathlib import Path
from typing import Any

import pytest
from app_github import FakeGitHub
from botocore.exceptions import ClientError
from browser_stand_in import Browser
from github_helpers import Terminal, install_on_open, key_file, req, stored, tools_for

from relay_cloud import github_params
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.github_app import set_up
from relay_cloud.github_host import GitHubHost

ID = github_params.ID_PARAMETER
KEY = github_params.KEY_PARAMETER


class Hostile:
    """The real client, with a signal fired at one point and optionally a failing id write."""

    def __init__(self, real: Any, when: str, fire: Any, *, fail_id: bool = False) -> None:
        self._real = real
        self._when = when
        self._fire = fire
        self._fail_id = fail_id
        self._done = False
        self.order: list[str] = []

    def put_parameter(self, **kwargs: Any) -> Any:
        name = kwargs["Name"]
        self.order.append(f"put {name.rsplit('-', 1)[-1]}")
        if name == ID and self._fail_id:
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutParameter")
        reply = self._real.put_parameter(**kwargs)
        if self._when == "restore" and name == KEY and "put id" in self.order:
            self._fire()
        if self._when == "between" and name == KEY:
            self._fire()
        if name == ID:
            self._done = True
            if self._when == "after":
                self._fire()
        return reply

    def delete_parameter(self, **kwargs: Any) -> Any:
        reply = self._real.delete_parameter(**kwargs)
        if self._when == "restore":
            self._fire()
        return reply

    def get_parameter(self, **kwargs: Any) -> Any:
        if self._when == "readback" and self._done:
            self._when = ""
            self._fire()
        return self._real.get_parameter(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def interrupt() -> None:
    _thread.interrupt_main()


def terminate() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def run(
    ssm: Any,
    github: FakeGitHub,
    host: GitHubHost,
    browser: Browser,
    terminal: Terminal,
    replacing: bool,
    when: str,
    fire: Any = interrupt,
) -> Any:
    install_on_open(github, browser)
    first = req(choice="new", personal=True, name="relay-first")
    if replacing:
        set_up(ssm, first, tools_for(host, browser, terminal))
        browser.join()
    before = stored(ssm)
    second = req(choice="new", personal=True, name="relay-second", replace=replacing)
    hostile = Hostile(ssm, when, fire, fail_id=(when == "restore"))
    return before, hostile, second


@pytest.mark.parametrize("replacing", [False, True])
@pytest.mark.parametrize("when", ["between", "after", "readback"])
def test_a_signal_during_the_pair_finishes_the_pair_and_says_it_is_saved(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
    replacing: bool,
    when: str,
) -> None:
    before, hostile, second = run(ssm, github, host, browser, terminal, replacing, when)
    capsys.readouterr()
    with pytest.raises(KeyboardInterrupt):
        set_up(hostile, second, tools_for(host, browser, terminal))
    now = stored(ssm)
    app = list(github.apps.values())[-1]
    assert now == (str(app.app_id), app.pem)
    assert now != before
    err = capsys.readouterr().err
    assert "Stopped. The App's id and key are saved." in err
    assert "relay-cloud up` again to finish" in err
    assert "before I could save" not in err


@pytest.mark.parametrize("replacing", [False, True])
def test_a_signal_during_a_restore_finishes_it_and_says_what_is_stored(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
    replacing: bool,
) -> None:
    before, hostile, second = run(ssm, github, host, browser, terminal, replacing, "restore")
    capsys.readouterr()
    with pytest.raises(KeyboardInterrupt):
        set_up(hostile, second, tools_for(host, browser, terminal))
    assert stored(ssm) == before
    err = capsys.readouterr().err
    assert "Nothing in Parameter Store changed." in err
    assert "I was stopped." in err
    assert "exists on GitHub, but relay has no key for it" in err


def test_sigterm_between_the_puts_is_held_and_then_raised(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, hostile, second = run(ssm, github, host, browser, terminal, False, "between", terminate)
    with pytest.raises(Terminated):
        set_up(hostile, second, tools_for(host, browser, terminal))
    app = list(github.apps.values())[-1]
    assert stored(ssm) == (str(app.app_id), app.pem)
    assert "The App's id and key are saved." in capsys.readouterr().err


def test_the_existing_app_path_holds_the_signal_too(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = github.make_app("mine")
    github.install(app, "me", ["me/repo"])
    request = req(choice="existing", app_id=str(app.app_id), key_file=key_file(tmp_path, app.pem))
    hostile = Hostile(ssm, "between", interrupt)
    with pytest.raises(KeyboardInterrupt):
        set_up(hostile, request, tools_for(host, browser, terminal))
    assert stored(ssm) == (str(app.app_id), app.pem)
    assert "The App's id and key are saved." in capsys.readouterr().err


def test_the_pair_is_checked_with_github_before_the_first_write(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    seen: list[str] = []

    class Watching:
        def __getattr__(self, name: str) -> Any:
            return getattr(ssm, name)

        def put_parameter(self, **kwargs: Any) -> Any:
            seen.append(github.requests[-1])
            return ssm.put_parameter(**kwargs)

    install_on_open(github, browser)
    set_up(Watching(), req(choice="new", personal=True), tools_for(host, browser, terminal))
    assert seen[0] == "GET /app"


def test_a_new_app_that_is_not_visible_yet_is_asked_again(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    github.hide_new_app = 3
    install_on_open(github, browser)
    out = set_up(
        ssm,
        req(choice="new", personal=True),
        tools_for(host, browser, terminal, sleep=lambda _: None),
    )
    assert out.status == "ready"
    assert github.requests.count("GET /app") >= 4


def test_a_refused_new_app_never_replaces_a_working_pair(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_on_open(github, browser)
    set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    browser.join()
    before = stored(ssm)
    capsys.readouterr()
    github.hide_after = max(github.apps)
    out = set_up(
        ssm,
        req(choice="new", personal=True, replace=True, name="relay-next"),
        tools_for(host, browser, terminal, sleep=lambda _: None),
    )
    assert out.status in ("unchecked", "key_rejected")
    assert stored(ssm) == before
    err = capsys.readouterr().err
    assert "so I kept the App you had, unchanged" in err
    assert "relay-next" in err
    assert "/settings/apps/relay-next" in err


def test_a_refused_new_app_is_saved_anyway_when_nothing_was_stored(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github.hide_new_app = 100
    out = set_up(
        ssm,
        req(choice="new", personal=True),
        tools_for(host, browser, terminal, sleep=lambda _: None),
    )
    app = next(iter(github.apps.values()))
    assert out.status == "unchecked"
    assert stored(ssm) == (str(app.app_id), app.pem)
    err = capsys.readouterr().err
    assert "are saved, but GitHub has not accepted them yet" in err


def test_a_read_back_that_fails_says_saved_not_unchanged(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Blind:
        done = False

        def __getattr__(self, name: str) -> Any:
            return getattr(ssm, name)

        def put_parameter(self, **kwargs: Any) -> Any:
            self.done = kwargs["Name"] == ID or self.done
            return ssm.put_parameter(**kwargs)

        def get_parameter(self, **kwargs: Any) -> Any:
            if self.done:
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetParameter")
            return ssm.get_parameter(**kwargs)

    out = set_up(Blind(), req(choice="new", personal=True), tools_for(host, browser, terminal))
    assert out.status == "unchecked"
    err = capsys.readouterr().err
    assert "are saved, but I couldn't read them back to check" in err
    assert "I changed nothing" not in err


def test_an_unusable_stored_key_is_not_blamed_on_github(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ssm.put_parameter(Name=ID, Value="5", Type="SecureString")
    ssm.put_parameter(Name=KEY, Value="not a key", Type="SecureString")
    terminal.answers = ["no"]
    out = set_up(ssm, req(personal=True), tools_for(host, browser, terminal))
    assert out.status == "key_rejected"
    said = capsys.readouterr().out
    assert "The stored key is not an unencrypted RSA private key." in said
    assert "GitHub does not accept" not in said
    assert github.requests == []


def test_a_failure_after_the_save_says_the_details_are_saved(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    install_on_open(github, browser)
    with pytest.raises(CloudError) as raised:
        set_up(
            ssm,
            req(choice="new", personal=True, allow="owner/nope"),
            tools_for(host, browser, terminal),
        )
    assert str(raised.value).startswith("The App's id and key are saved. ")
    assert str(raised.value).endswith("Run `uv run relay-cloud up` again to finish.")
    assert stored(ssm) is not None


def test_the_installation_token_is_revoked_and_a_failed_revoke_is_ignored(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    install_on_open(github, browser)
    set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    assert len(github.revoked) == 1
    assert github.tokens == {}
    github.refuse_revoke = True
    again = set_up(ssm, req(choice="new", personal=True), tools_for(host, browser, terminal))
    assert again.status == "ready"
    assert "DELETE /installation/token" in github.requests


def test_a_list_cut_at_a_thousand_says_so(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_on_open(github, browser, [f"owner/r{n}" for n in range(1001)])
    set_up(ssm, req(choice="new", personal=True, allow="none"), tools_for(host, browser, terminal))
    assert "more than 1000 repositories" in capsys.readouterr().out

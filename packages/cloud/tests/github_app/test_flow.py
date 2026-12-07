"""The App step end to end: a fake GitHub, Parameter Store in the AWS stand-in, and an HTTP client
standing in for the owner's browser."""

import _thread
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from app_github import FakeGitHub
from browser_stand_in import Browser
from github_helpers import BrokenWrites, Terminal, key_file, stored

from relay_cloud import github_params
from relay_cloud.errors import CloudError
from relay_cloud.github_app import Outcome, Request, Tools, set_up
from relay_cloud.github_host import GitHubHost
from relay_publish.appconfig import AppConfig
from relay_publish.tokens import InstallationTokens

REPOS = ["owner/one", "owner/two"]


def tools_for(host: GitHubHost, browser: Browser, terminal: Terminal, **more: Any) -> Tools:
    options: dict[str, Any] = {
        "opener": browser.open,
        "read": terminal,
        "environ": {},
        "poll_seconds": 0.05,
        "callback_seconds": 20,
        "install_seconds": 10,
    }
    options.update(more)
    return Tools(host=host, **options)


def install_on_open(github: FakeGitHub, browser: Browser, repos: list[str] = REPOS) -> None:
    browser.installs = lambda: github.install(list(github.apps.values())[-1], "owner", repos)


def test_new_app_is_made_stored_and_installed(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_on_open(github, browser)
    out = set_up(
        ssm, Request(wanted=("owner/one", "owner/three")), tools_for(host, browser, terminal)
    )
    browser.join()
    app = next(iter(github.apps.values()))
    assert stored(ssm) == (str(app.app_id), app.pem)
    assert out == Outcome("ready", app.name, ("owner",), tuple(REPOS), ("owner/three",), True)
    assert github.conversions == 1
    assert github.manifests[0]["default_permissions"] == {
        "contents": "write",
        "pull_requests": "write",
    }
    assert "hook_attributes" not in github.manifests[0]
    assert browser.opened[1] == f"{github.url}/apps/{app.slug}/installations/new"
    assert browser.final is not None
    assert browser.final.status_code == 200
    said = capsys.readouterr().out
    assert "owner/one, owner/two" in said
    assert "Not included yet: owner/three" in said
    assert terminal.asked[0].startswith("Which one")
    assert terminal.asked[1].startswith("Should the App belong")
    assert terminal.asked[2].startswith("Name for the App")


def test_the_ssm_parameters_are_secure_strings(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    install_on_open(github, browser)
    set_up(ssm, Request(), tools_for(host, browser, terminal))
    for name in (github_params.ID_PARAMETER, github_params.KEY_PARAMETER):
        assert ssm.get_parameter(Name=name)["Parameter"]["Type"] == "SecureString"


def test_organization_posts_to_the_organization(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    install_on_open(github, browser)
    terminal.answers = ["1", "organization", "acme", "relay-acme"]
    set_up(ssm, Request(), tools_for(host, browser, terminal))
    browser.join()
    assert "POST /organizations/acme/settings/apps/new" in github.requests
    assert next(iter(github.apps.values())).owner == "acme"


def test_a_taken_name_is_read_from_the_reply(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    github.taken.add("relay-mine")
    install_on_open(github, browser)
    out = set_up(
        ssm,
        Request(choice="new", personal=True, name="relay-mine"),
        tools_for(host, browser, terminal),
    )
    assert out.name == "relay-mine-2"
    assert browser.opened[1] == f"{github.url}/apps/relay-mine-2/installations/new"


def test_the_manifest_asks_for_what_the_token_requests(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    tmp_path: Path,
) -> None:
    install_on_open(github, browser)
    set_up(
        ssm,
        Request(choice="new", personal=True, name="relay-x"),
        tools_for(host, browser, terminal),
    )
    app = next(iter(github.apps.values()))
    path = key_file(tmp_path, app.pem)
    InstallationTokens(AppConfig(str(app.app_id), path, github.url), "owner/one").current()
    assert github.token_requests[-1]["permissions"] == github.manifests[0]["default_permissions"]


def test_a_second_run_leaves_a_working_app_alone(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_on_open(github, browser)
    set_up(ssm, Request(choice="new", personal=True), tools_for(host, browser, terminal))
    before, conversions, opened = stored(ssm), github.conversions, list(browser.opened)
    capsys.readouterr()
    again = set_up(ssm, Request(choice="new", personal=True), tools_for(host, browser, terminal))
    assert again.status == "ready"
    assert not again.changed
    assert again.repositories == tuple(REPOS)
    assert stored(ssm) == before
    assert github.conversions == conversions
    assert browser.opened == opened
    said = capsys.readouterr().out
    assert "already set up" in said
    assert again.name in said
    assert "owner/one" in said


def test_a_rejected_key_is_reported_and_replaced_only_on_yes(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    install_on_open(github, browser)
    set_up(ssm, Request(choice="new", personal=True), tools_for(host, browser, terminal))
    github.rotate_key(next(iter(github.apps.values())))
    before = stored(ssm)
    terminal.answers = ["no"]
    out = set_up(ssm, Request(personal=True), tools_for(host, browser, terminal))
    assert out.status == "key_rejected"
    assert stored(ssm) == before
    terminal.answers = ["yes", "1", "relay-second"]
    out = set_up(ssm, Request(personal=True), tools_for(host, browser, terminal))
    assert out.status == "ready"
    assert out.changed
    assert stored(ssm) != before
    assert stored(ssm)[0] == str(list(github.apps.values())[-1].app_id)  # type: ignore[index]


def test_half_stored_details_count_as_broken(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    ssm.put_parameter(Name=github_params.ID_PARAMETER, Value="5", Type="SecureString")
    terminal.answers = ["no"]
    out = set_up(ssm, Request(), tools_for(host, browser, terminal))
    assert out.status == "key_rejected"
    assert github.requests == []


def test_an_app_the_owner_has_is_checked_then_stored(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    tmp_path: Path,
) -> None:
    app = github.make_app("mine")
    github.install(app, "me", ["me/repo"])
    path = key_file(tmp_path, app.pem)
    request = Request(choice="existing", app_id=str(app.app_id), key_file=path)
    out = set_up(ssm, request, tools_for(host, browser, terminal))
    assert stored(ssm) == (str(app.app_id), app.pem)
    assert out.status == "ready"
    assert out.repositories == ("me/repo",)
    assert browser.opened == []


def test_an_existing_app_with_the_wrong_key_or_file_stores_nothing(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    tmp_path: Path,
) -> None:
    one, two = github.make_app("one"), github.make_app("two")
    path = key_file(tmp_path, two.pem)
    with pytest.raises(CloudError, match="did not accept that id and key"):
        set_up(
            ssm,
            Request(choice="existing", app_id=str(one.app_id), key_file=path),
            tools_for(host, browser, terminal),
        )
    path.chmod(0o644)
    with pytest.raises(CloudError, match="chmod 600"):
        set_up(
            ssm,
            Request(choice="existing", app_id=str(two.app_id), key_file=path),
            tools_for(host, browser, terminal),
        )
    assert stored(ssm) is None


def test_skipping_changes_nothing(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    assert (
        set_up(ssm, Request(choice="skip"), tools_for(host, browser, terminal)).status == "skipped"
    )
    assert stored(ssm) is None
    assert github.requests == []
    assert browser.opened == []


def test_without_a_terminal_it_skips(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("relay_cloud.prompts.interactive", lambda: False)
    out = set_up(ssm, Request(), tools_for(host, browser, Terminal()))
    assert out.status == "skipped"
    assert stored(ssm) is None


def test_a_code_github_refuses_stores_nothing(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    github.refuse_codes = True
    with pytest.raises(CloudError, match="used already or has expired"):
        set_up(ssm, Request(choice="new", personal=True), tools_for(host, browser, terminal))
    assert stored(ssm) is None


def test_no_browser_says_what_to_do(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def by_hand(url: str) -> bool:
        browser.opened.append(url)
        if "/installations/new" in url:
            browser.installs()
        else:
            browser.start(url)
        return False

    install_on_open(github, browser)
    tools = tools_for(host, browser, terminal, opener=by_hand)
    out = set_up(ssm, Request(choice="new", personal=True), tools)
    assert out.status == "ready"
    said = capsys.readouterr().out
    assert "couldn't open a browser" in said
    assert browser.opened[0] in said
    assert "ssh -L" in said


def test_over_ssh_no_browser_is_tried(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(url: str) -> bool:
        raise AssertionError("a browser was started")

    monkeypatch.setattr("webbrowser.open", never)
    assert Tools(environ={"SSH_CONNECTION": "1 2 3 4"}).open("http://127.0.0.1:1/") is False


def test_the_wait_for_the_owner_has_a_limit(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    browser.follow = False
    tools = tools_for(host, browser, terminal, callback_seconds=0.5)
    with pytest.raises(CloudError, match="didn't send you back"):
        set_up(ssm, Request(choice="new", personal=True), tools)
    assert stored(ssm) is None


def interrupt_when(condition: Any) -> threading.Thread:
    def run() -> None:
        deadline = time.monotonic() + 20
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        _thread.interrupt_main()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_ctrl_c_while_waiting_for_the_owner(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    browser.follow = False
    interrupt_when(lambda: bool(browser.opened))
    with pytest.raises(KeyboardInterrupt):
        set_up(ssm, Request(choice="new", personal=True), tools_for(host, browser, terminal))
    assert "Nothing was made" in capsys.readouterr().err
    assert stored(ssm) is None
    assert github.conversions == 0


def test_ctrl_c_during_the_exchange(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github.hold_conversion.clear()
    interrupt_when(lambda: github.conversions == 1)
    with pytest.raises(KeyboardInterrupt):
        set_up(ssm, Request(choice="new", personal=True), tools_for(host, browser, terminal))
    github.hold_conversion.set()
    assert "may exist without a key stored" in capsys.readouterr().err
    assert stored(ssm) is None


def test_ctrl_c_while_saving(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def interrupted() -> None:
        _thread.interrupt_main()
        time.sleep(5)

    with pytest.raises(KeyboardInterrupt):
        set_up(
            BrokenWrites(ssm, interrupted),
            Request(choice="new", personal=True),
            tools_for(host, browser, terminal),
        )
    err = capsys.readouterr().err
    assert "relay has no key for it" in err
    assert "/settings/apps/" in err


def test_ctrl_c_while_waiting_for_the_install_skips_the_wait(
    github: FakeGitHub, host: GitHubHost, ssm: Any, browser: Browser, terminal: Terminal
) -> None:
    interrupt_when(lambda: len(browser.opened) == 2)
    out = set_up(ssm, Request(choice="new", personal=True), tools_for(host, browser, terminal))
    assert out.status == "not_installed"
    assert stored(ssm) is not None


def test_a_failed_write_says_the_key_is_lost(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = set_up(
        BrokenWrites(ssm),
        Request(choice="new", personal=True, name="relay-lost"),
        tools_for(host, browser, terminal),
    )
    assert out.status == "key_lost"
    assert stored(ssm) is None
    err = capsys.readouterr().err
    app = next(iter(github.apps.values()))
    assert "exists on GitHub, but relay has no key for it" in err
    assert f"{github.url}/settings/apps/{app.slug}" in err
    assert "relay-cloud up" in err
    assert "Use an App I already have" in err

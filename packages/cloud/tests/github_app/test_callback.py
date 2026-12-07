"""The loopback page, driven over HTTP, and the one search for secrets in everything the step did."""

import logging
import subprocess
import threading
from pathlib import Path
from typing import Any

import httpx2
import pytest
from app_github import FakeGitHub
from browser_stand_in import Browser
from github_helpers import Terminal, req

from aws_sandbox import Sandbox
from relay_cloud.errors import CloudError
from relay_cloud.github_app import Tools, set_up
from relay_cloud.github_callback import Callback
from relay_cloud.github_host import GitHubHost
from relay_cloud.github_manifest import manifest
from stand_in_world import Moto

SETTINGS = "https://github.com/settings/apps"


@pytest.fixture
def page() -> Any:
    callback = Callback("https://github.com", "relay-test", None, SETTINGS)
    yield callback
    callback.close()


def get(page: Callback, path: str, host: str | None = None, method: str = "GET") -> httpx2.Response:
    headers = {"Host": host or page.host}
    with httpx2.Client() as client:
        return client.request(method, f"http://127.0.0.1:{page.port}{path}", headers=headers)


def test_the_page_carries_the_manifest_and_strict_headers(page: Callback) -> None:
    response = get(page, "/")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    csp = response.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp
    assert "form-action https://github.com" in csp
    assert "script-src" not in csp
    assert "unsafe" not in csp
    assert f"state={page.state}" in response.text
    assert "relay-test" in response.text


def test_a_wrong_state_is_refused_and_the_right_one_still_works(page: Callback) -> None:
    assert get(page, "/callback?code=abc&state=nope").status_code == 400
    assert get(page, "/callback?code=abc").status_code == 400
    assert get(page, f"/callback?code=a/../b&state={page.state}").status_code == 400
    kept = get(page, f"/callback?code=abc&state={page.state}")
    assert kept.status_code == 303
    assert kept.headers["Location"] == "/done"
    assert "abc" not in kept.headers["Location"]
    assert get(page, "/done").status_code == 200
    assert page.wait(2) == "abc"


def test_a_second_valid_callback_is_told_another_app_was_made(page: Callback) -> None:
    assert get(page, f"/callback?code=one&state={page.state}").status_code == 303
    second = get(page, f"/callback?code=two&state={page.state}")
    assert second.status_code == 303
    assert second.headers["Location"] == "/another"
    text = get(page, "/another").text
    assert "second App" in text
    assert SETTINGS in text
    assert page.extra == 1
    assert page.wait(2) == "one"


def test_another_host_header_is_refused(page: Callback) -> None:
    assert get(page, "/", host="evil.example").status_code == 400
    assert get(page, f"/callback?code=abc&state={page.state}", host="localhost").status_code == 400
    assert not page.arrived


def test_everything_else_is_an_error(page: Callback) -> None:
    assert get(page, "/elsewhere").status_code == 404
    assert get(page, "/", method="POST").status_code == 405
    assert get(page, "/?x=1").status_code == 404


def test_the_page_logs_nothing(
    page: Callback, caplog: pytest.LogCaptureFixture, capsys: Any
) -> None:
    get(page, f"/callback?code=secretcode&state={page.state}")
    assert "secretcode" not in capsys.readouterr().err + capsys.readouterr().out + caplog.text


def test_it_listens_on_loopback_only(page: Callback) -> None:
    assert page._server.server_address[0] == "127.0.0.1"


def test_the_wait_ends_at_its_limit(page: Callback) -> None:
    assert page.wait(0.3) is None


def test_github_hosts_other_than_loopback_are_refused() -> None:
    with pytest.raises(CloudError):
        GitHubHost("https://example.com", "https://api.example.com")
    with pytest.raises(CloudError):
        GitHubHost("http://127.0.0.1:1", "http://10.0.0.1:2")
    GitHubHost()


def test_the_manifest_has_no_webhook_and_a_loopback_redirect() -> None:
    made = manifest("n", "http://127.0.0.1:1/callback")
    assert made["public"] is False
    assert "hook_attributes" not in made
    assert "default_events" not in made
    assert "workflows" not in made["default_permissions"]
    assert made["redirect_url"].startswith("http://127.0.0.1:")


def test_a_second_callback_while_the_exchange_runs_is_reported(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github.hold_conversion.clear()
    results: list[Any] = []

    def late() -> None:
        while github.conversions == 0:
            threading.Event().wait(0.02)
        url = browser.locations[0]
        reply = httpx2.get(url)
        results.append(reply.status_code)
        results.append(httpx2.get(url.split("/callback")[0] + reply.headers["Location"]).text)
        github.hold_conversion.set()

    threading.Thread(target=late, daemon=True).start()
    browser.installs = lambda: github.install(list(github.apps.values())[-1], "o", ["o/r"])
    tools = Tools(
        host=host,
        opener=browser.open,
        read=terminal,
        environ={},
        poll_seconds=0.05,
        callback_seconds=20,
        install_seconds=10,
    )
    assert set_up(ssm, req(choice="new", personal=True), tools).status == "ready"
    assert results[0] == 303
    assert "second App" in results[1]
    assert "more App" in capsys.readouterr().err


def test_no_secret_is_printed_logged_written_or_passed_to_a_process(
    github: FakeGitHub,
    host: GitHubHost,
    ssm: Any,
    browser: Browser,
    terminal: Terminal,
    world: tuple[Moto, Sandbox],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    started: list[str] = []
    real = subprocess.Popen.__init__

    def recording(self: Any, args: Any, *rest: Any, **more: Any) -> None:
        started.append(repr((args, more.get("env"))))
        real(self, args, *rest, **more)

    monkeypatch.setattr(subprocess.Popen, "__init__", recording)
    browser.installs = lambda: github.install(list(github.apps.values())[-1], "o", ["o/r"])
    tools = Tools(
        host=host,
        opener=browser.open,
        read=terminal,
        environ={},
        poll_seconds=0.05,
        callback_seconds=20,
        install_seconds=10,
    )
    set_up(ssm, req(choice="new", personal=True), tools)
    browser.join()
    set_up(ssm, req(choice="new", personal=True), tools)
    app = next(iter(github.apps.values()))
    code = browser.locations[0].split("code=")[1].split("&")[0]
    secrets_ = [*github.secrets_handed_out(), code]
    assert len(secrets_) >= 4
    assert all(len(s) > 8 for s in secrets_)
    seen = capsys.readouterr()
    where: dict[str, str] = {
        "stdout": seen.out,
        "stderr": seen.err,
        "log": "\n".join(r.getMessage() for r in caplog.records if r.threadName != "browser"),
        "opened": " ".join(browser.opened),
        "processes": " ".join(started),
    }
    for path in (world[1].home, tmp_path):
        for file in path.rglob("*"):
            if file.is_file():
                where[str(file)] = file.read_text(errors="ignore")
    for secret in secrets_:
        for place, text in where.items():
            assert secret not in text, f"a secret reached {place}"
    stored_pem = ssm.get_parameter(Name="/relay/secrets/github-app-key", WithDecryption=True)
    assert stored_pem["Parameter"]["Value"] == app.pem
    assert secrets_[0] in app.pem

import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from idp_fixture import CLIENT_ID, EMAIL, OTHER_KEY, SUB, FakeIdp
from typer.testing import CliRunner, Result

from relay_cli.auth import MemoryStore, Tokens
from relay_cli.main import app

runner = CliRunner()


class Browser:
    """Plays the browser: finds the URL login printed, visits it, and follows the redirect."""

    def __init__(self, stray: bool = False, refused: bool = False) -> None:
        self.stray = stray
        self.refused = refused
        self.url = ""
        self.page = ""
        self.stray_status = 0
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _printed_url(self) -> str:
        for _ in range(1500):
            buffer: Any = getattr(sys.stdout, "buffer", None)
            text = buffer.getvalue().decode() if hasattr(buffer, "getvalue") else ""
            for line in text.splitlines():
                if "/oauth2/authorize?" in line:
                    return line.strip()
            time.sleep(0.02)
        raise AssertionError("login never printed the authorize URL")

    def _run(self) -> None:
        try:
            self.url = self._printed_url()
            if self.stray:
                redirect = parse_qs(urlsplit(self.url).query)["redirect_uri"][0]
                other = redirect.replace("/callback", "/elsewhere")
                with pytest.raises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(other, timeout=5)
                self.stray_status = caught.value.code
            try:
                with urllib.request.urlopen(self.url, timeout=10) as response:
                    self.page = response.read().decode()
            except urllib.error.HTTPError as refusal:
                if not self.refused or refusal.code != 400:
                    raise
        except BaseException as error:
            self.error = error

    def __enter__(self) -> "Browser":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._thread.join(timeout=60)
        assert self.error is None, self.error


def login(
    idp: FakeIdp,
    store: MemoryStore,
    *extra: str,
    browser: Browser | None = None,
    url: str | None = None,
) -> Result:
    args = [
        "login",
        "--auth-url",
        url or idp.url,
        "--issuer",
        idp.issuer,
        "--client-id",
        CLIENT_ID,
        "--port",
        "0",
        "--no-browser",
        *extra,
    ]
    with browser or Browser() as _:
        return runner.invoke(app, args, obj=store)


def printed_url(result: Result) -> str:
    return next(line for line in result.output.splitlines() if "/oauth2/authorize?" in line)


def without_url(result: Result) -> str:
    url = printed_url(result)
    return result.output.replace(url, "")


def secrets_of(idp: FakeIdp) -> list[str]:
    found = [*idp.issued, idp.authorize_queries[0]["state"]]
    found += [
        request["code_verifier"] for request in idp.token_requests if "code_verifier" in request
    ]
    found += [request["code"] for request in idp.token_requests if "code" in request]
    return found


def test_full_login_stores_tokens_and_prints_email(idp: FakeIdp) -> None:
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines()[-1] == f"logged in as {EMAIL}"
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.email == EMAIL
    assert stored.access_token in idp.issued
    assert stored.refresh_token in idp.refresh_tokens
    assert stored.expires_at > time.time() + 3000
    assert list(store.entries) == [CLIENT_ID]


def test_authorize_request_carries_every_parameter(idp: FakeIdp) -> None:
    store = MemoryStore()
    result = login(idp, store, "--scopes", "openid email local-api/runs:read")
    assert result.exit_code == 0, result.output
    query = idp.authorize_queries[0]
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["scope"] == "openid email local-api/runs:read"
    assert query["code_challenge_method"] == "S256"
    assert query["redirect_uri"].startswith("http://localhost:")
    assert query["redirect_uri"].endswith("/callback")
    assert len(query["state"]) >= 32
    assert len(query["nonce"]) >= 32
    verifier = idp.token_requests[0]["code_verifier"]
    assert len(verifier) >= 43
    exchange = idp.token_requests[0]
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["redirect_uri"] == query["redirect_uri"]
    assert exchange["client_id"] == CLIENT_ID
    assert "client_secret" not in exchange


def test_default_scopes_and_environment_configuration(idp: FakeIdp) -> None:
    store = MemoryStore()
    env = {
        "RELAY_AUTH_URL": idp.url,
        "RELAY_AUTH_ISSUER": idp.issuer,
        "RELAY_CLI_CLIENT_ID": CLIENT_ID,
    }
    with Browser():
        result = runner.invoke(app, ["login", "--port", "0", "--no-browser"], obj=store, env=env)
    assert result.exit_code == 0, result.output
    assert (
        idp.authorize_queries[0]["scope"] == "openid email relay-api/runs:read relay-api/runs:write"
    )

    scoped = {**env, "RELAY_AUTH_SCOPES": "openid api/runs:write"}
    with Browser():
        result = runner.invoke(app, ["login", "--port", "0", "--no-browser"], obj=store, env=scoped)
    assert result.exit_code == 0, result.output
    assert idp.authorize_queries[1]["scope"] == "openid api/runs:write"


def test_browser_is_opened_unless_disabled(idp: FakeIdp, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    def visit(url: str) -> bool:
        opened.append(url)
        threading.Thread(target=lambda: urllib.request.urlopen(url, timeout=10).read()).start()
        return True

    monkeypatch.setattr(webbrowser, "open", visit)
    args = [
        "login",
        "--auth-url",
        idp.url,
        "--issuer",
        idp.issuer,
        "--client-id",
        CLIENT_ID,
        "--port",
        "0",
    ]
    result = runner.invoke(app, args, obj=MemoryStore())
    assert result.exit_code == 0, result.output
    assert opened == [printed_url(result)]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("error", "access_denied: the owner said no"),
        ("no_code", "no authorization code"),
    ],
)
def test_bad_callbacks_are_refused(idp: FakeIdp, mode: str, expected: str) -> None:
    idp.authorize_mode = mode
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1
    assert expected in result.output
    assert store.entries == {}
    assert idp.token_requests == []


def test_wrong_nonce_is_refused(idp: FakeIdp) -> None:
    idp.nonce_override = "somebody-elses-nonce"
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1
    assert "nonce" in result.output
    assert store.entries == {}


def test_token_endpoint_refusal_shows_provider_error(idp: FakeIdp) -> None:
    idp.refuse_token = True
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1
    assert "invalid_grant" in result.output
    assert store.entries == {}


def test_token_answer_without_access_token_is_refused(idp: FakeIdp) -> None:
    idp.omit_access_token = True
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1
    assert store.entries == {}


def test_output_and_callback_page_hold_no_secrets(idp: FakeIdp) -> None:
    store = MemoryStore()
    browser = Browser()
    result = login(idp, store, browser=browser)
    assert result.exit_code == 0, result.output
    hidden = secrets_of(idp)
    assert len(hidden) >= 6
    for value in hidden:
        assert value not in without_url(result)
        assert value not in browser.page
    url = printed_url(result)
    assert idp.authorize_queries[0]["state"] in url
    assert idp.token_requests[0]["code_verifier"] not in url
    assert browser.page


@pytest.mark.parametrize("mode", ["error", "no_code"])
def test_refusals_hold_no_secrets(idp: FakeIdp, mode: str) -> None:
    idp.authorize_mode = mode
    result = login(idp, MemoryStore())
    assert idp.authorize_queries[0]["state"] not in without_url(result)


def test_taken_port_is_an_error(idp: FakeIdp) -> None:
    store = MemoryStore()
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = held.getsockname()[1]
        args = [
            "login",
            "--auth-url",
            idp.url,
            "--issuer",
            idp.issuer,
            "--client-id",
            CLIENT_ID,
            "--no-browser",
        ]
        result = runner.invoke(app, [*args, "--port", str(port)], obj=store)
    assert result.exit_code == 2
    assert str(port) in result.output
    assert store.entries == {}


def test_wait_times_out(idp: FakeIdp) -> None:
    store = MemoryStore()
    args = [
        "login",
        "--auth-url",
        idp.url,
        "--issuer",
        idp.issuer,
        "--client-id",
        CLIENT_ID,
        "--port",
        "0",
    ]
    result = runner.invoke(app, [*args, "--no-browser", "--timeout", "0.3"], obj=store)
    assert result.exit_code == 1
    assert "no sign-in arrived within 0.3 seconds" in result.output
    assert store.entries == {}


def test_stray_request_does_not_end_the_wait(idp: FakeIdp) -> None:
    store = MemoryStore()
    browser = Browser(stray=True)
    result = login(idp, store, browser=browser)
    assert browser.stray_status == 404
    assert result.exit_code == 0, result.output
    assert store.get(CLIENT_ID)


@pytest.mark.parametrize(
    ("args", "env", "message"),
    [
        (
            [],
            {"RELAY_CLI_CLIENT_ID": "c", "RELAY_AUTH_ISSUER": "https://i.example"},
            "RELAY_AUTH_URL",
        ),
        (
            [],
            {"RELAY_AUTH_URL": "https://x.example", "RELAY_CLI_CLIENT_ID": "c"},
            "RELAY_AUTH_ISSUER",
        ),
        (
            [],
            {"RELAY_AUTH_URL": "https://x.example", "RELAY_AUTH_ISSUER": "https://i.example"},
            "RELAY_CLI_CLIENT_ID",
        ),
        (
            ["--client-id", "c"],
            {"RELAY_AUTH_URL": "http://auth.example.com", "RELAY_AUTH_ISSUER": "https://i.example"},
            "https",
        ),
        (
            ["--client-id", "c"],
            {
                "RELAY_AUTH_URL": "https://x.example",
                "RELAY_AUTH_ISSUER": "http://issuer.example.com",
            },
            "RELAY_AUTH_ISSUER must be an https URL",
        ),
    ],
)
def test_bad_configuration_is_an_error(args: list[str], env: dict[str, str], message: str) -> None:
    store = MemoryStore()
    result = runner.invoke(app, ["login", "--no-browser", *args], obj=store, env=env)
    assert result.exit_code == 2
    assert message in result.output
    assert len(result.output.strip().splitlines()) == 1
    assert store.entries == {}


def test_insecure_non_loopback_url_is_refused_and_https_accepted() -> None:
    from relay_cli.auth import ConfigError, check_url

    assert (
        check_url("https://x.auth.us-west-2.amazoncognito.com/")
        == "https://x.auth.us-west-2.amazoncognito.com"
    )
    assert check_url("http://localhost:9000") == "http://localhost:9000"
    assert check_url("http://[::1]:9000") == "http://[::1]:9000"
    for bad in (
        "http://example.com",
        "ftp://localhost",
        "http://127.0.0.1.example.com",
        "https://",
    ):
        with pytest.raises(ConfigError):
            check_url(bad)


def logged_in(idp: FakeIdp) -> MemoryStore:
    store = MemoryStore()
    assert login(idp, store).exit_code == 0
    return store


def test_logout_revokes_and_removes_the_entry(idp: FakeIdp) -> None:
    store = logged_in(idp)
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    result = runner.invoke(
        app, ["logout", "--auth-url", idp.url, "--client-id", CLIENT_ID], obj=store
    )
    assert result.exit_code == 0, result.output
    assert store.entries == {}
    assert idp.revoke_requests == [{"token": stored.refresh_token, "client_id": CLIENT_ID}]
    assert stored.access_token not in result.output
    assert stored.refresh_token
    assert stored.refresh_token not in result.output


def test_logout_removes_the_entry_when_revoke_fails(idp: FakeIdp) -> None:
    store = logged_in(idp)
    idp.revoke_status = 500
    result = runner.invoke(
        app, ["logout", "--auth-url", idp.url, "--client-id", CLIENT_ID], obj=store
    )
    assert result.exit_code == 0, result.output
    assert "warning" in result.output
    assert store.entries == {}


def test_logout_removes_the_entry_when_the_provider_is_unreachable(idp: FakeIdp) -> None:
    store = logged_in(idp)
    dead = idp.url
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{probe.getsockname()[1]}"
    result = runner.invoke(app, ["logout", "--auth-url", dead, "--client-id", CLIENT_ID], obj=store)
    assert result.exit_code == 0, result.output
    assert "warning" in result.output
    assert store.entries == {}


def test_whoami_when_logged_in(idp: FakeIdp) -> None:
    store = logged_in(idp)
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    result = runner.invoke(app, ["whoami", "--client-id", CLIENT_ID], obj=store)
    assert result.exit_code == 0, result.output
    lines = result.output.strip().splitlines()
    assert lines[0] == EMAIL
    assert lines[1].startswith("access token expires 20")
    assert stored.access_token not in result.output


def test_whoami_when_nobody_is_logged_in() -> None:
    result = runner.invoke(app, ["whoami", "--client-id", CLIENT_ID], obj=MemoryStore())
    assert result.exit_code == 1
    assert "no one is logged in" in result.output


def test_login_whoami_logout_through_the_private_file(idp: FakeIdp, auth_directory: Path) -> None:
    args = ["--client-id", CLIENT_ID]
    with Browser():
        result = runner.invoke(
            app,
            [
                "login",
                "--auth-url",
                idp.url,
                "--issuer",
                idp.issuer,
                *args,
                "--port",
                "0",
                "--no-browser",
            ],
        )
    assert result.exit_code == 0, result.output
    assert auth_directory.stat().st_mode & 0o777 == 0o700
    (file,) = auth_directory.glob("*.json")
    assert file.stat().st_mode & 0o777 == 0o600
    stored = Tokens.load(file.read_text())
    assert stored is not None
    assert stored.access_token not in result.output
    whoami = runner.invoke(app, ["whoami", *args])
    assert whoami.exit_code == 0, whoami.output
    assert whoami.output.splitlines()[0] == EMAIL
    out = runner.invoke(app, ["logout", "--auth-url", idp.url, *args])
    assert out.exit_code == 0, out.output
    assert list(auth_directory.glob("*.json")) == []
    assert idp.revoke_requests[0]["token"] == stored.refresh_token


def test_unsafe_store_is_an_error_not_a_traceback(idp: FakeIdp, auth_directory: Path) -> None:
    auth_directory.mkdir(mode=0o755)
    auth_directory.chmod(0o755)
    result = runner.invoke(app, ["whoami", "--client-id", CLIENT_ID])
    assert result.exit_code == 2
    assert "0700" in result.output


def test_a_redirect_from_the_token_endpoint_is_not_followed(idp: FakeIdp) -> None:
    idp.redirect_token = True
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1
    assert "HTTP 307" in result.output
    assert idp.followed == []
    assert store.entries == {}


def test_every_token_is_verified_against_the_issuers_keys_once(idp: FakeIdp) -> None:
    result = login(idp, MemoryStore())
    assert result.exit_code == 0, result.output
    assert idp.jwks_requests == 1


@pytest.mark.parametrize(
    ("setting", "value", "expected"),
    [
        ("signing_key", OTHER_KEY, "signature"),
        ("header_overrides", {"alg": "none"}, "RS256"),
        ("header_overrides", {"kid": "ghost"}, "does not publish"),
        ("access_overrides", {"iss": "https://elsewhere.example"}, "another issuer"),
        ("access_overrides", {"client_id": "someone-else"}, "another client"),
        ("access_overrides", {"token_use": "id"}, "not an access token"),
        ("access_overrides", {"exp": 1}, "expired"),
        ("id_overrides", {"aud": "someone-else"}, "another client"),
        ("id_overrides", {"token_use": "access"}, "not an id token"),
    ],
)
def test_unverifiable_tokens_are_refused(
    idp: FakeIdp, setting: str, value: object, expected: str
) -> None:
    setattr(idp, setting, value)
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1
    assert expected in result.output
    assert store.entries == {}


def test_an_openid_login_without_an_id_token_is_refused(idp: FakeIdp) -> None:
    idp.omit_id_token = True
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1
    assert "no ID token" in result.output
    assert store.entries == {}


def test_a_login_without_openid_needs_no_id_token(idp: FakeIdp) -> None:
    idp.omit_id_token = True
    store = MemoryStore()
    result = login(idp, store, "--scopes", "email")
    assert result.exit_code == 0, result.output
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.sub == SUB
    assert stored.email is None


def test_whoami_prints_the_email_and_expiry_only(idp: FakeIdp) -> None:
    store = logged_in(idp)
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    result = runner.invoke(app, ["whoami", "--client-id", CLIENT_ID], obj=store)
    assert len(result.output.strip().splitlines()) == 2
    for secret in (stored.access_token, stored.refresh_token, stored.sub, *idp.issued):
        assert secret
        assert secret not in result.output


def file_login(idp: FakeIdp, auth_directory: Path) -> Path:
    with Browser():
        result = runner.invoke(
            app,
            [
                *("login", "--auth-url", idp.url, "--issuer", idp.issuer),
                *("--client-id", CLIENT_ID, "--port", "0", "--no-browser"),
            ],
        )
    assert result.exit_code == 0, result.output
    (file,) = auth_directory.glob("*.json")
    return file


def logout_args(idp: FakeIdp) -> list[str]:
    return ["logout", "--auth-url", idp.url, "--client-id", CLIENT_ID]


def test_logout_removes_a_file_that_is_too_open_without_revoking(
    idp: FakeIdp, auth_directory: Path
) -> None:
    file = file_login(idp, auth_directory)
    file.chmod(0o644)
    result = runner.invoke(app, logout_args(idp))
    assert result.exit_code == 0, result.output
    assert "0600" in result.output
    assert not file.exists()
    assert idp.revoke_requests == []


def test_logout_removes_a_login_in_a_directory_that_is_too_open(
    idp: FakeIdp, auth_directory: Path
) -> None:
    file = file_login(idp, auth_directory)
    auth_directory.chmod(0o755)
    result = runner.invoke(app, logout_args(idp))
    assert result.exit_code == 0, result.output
    assert not file.exists()


def test_logout_removes_a_symlinked_login_and_leaves_its_target(
    idp: FakeIdp, auth_directory: Path, tmp_path: Path
) -> None:
    file = file_login(idp, auth_directory)
    target = tmp_path / "target"
    target.write_text(file.read_text())
    file.unlink()
    file.symlink_to(target)
    result = runner.invoke(app, logout_args(idp))
    assert result.exit_code == 0, result.output
    assert not file.is_symlink()
    assert target.exists()
    assert idp.revoke_requests == []


def test_logout_with_nothing_stored_succeeds(idp: FakeIdp) -> None:
    result = runner.invoke(app, logout_args(idp))
    assert result.exit_code == 0, result.output
    assert idp.revoke_requests == []


def test_control_characters_in_the_email_never_reach_the_terminal(
    idp: FakeIdp, auth_directory: Path
) -> None:
    idp.id_overrides = {"email": "owner\x1b[2J\r\n@example.com"}
    file_login_result = login(idp, MemoryStore())
    assert file_login_result.exit_code == 0, file_login_result.output
    assert "\x1b" not in file_login_result.output
    assert "\r" not in file_login_result.output
    assert (
        file_login_result.output.strip().splitlines()[-1] == "logged in as owner?[2J??@example.com"
    )
    store = MemoryStore()
    store.set(CLIENT_ID, Tokens("a", None, time.time() + 600, "x\x1b]0;pwn\x07y", "s").dump())
    shown = runner.invoke(app, ["whoami", "--client-id", CLIENT_ID], obj=store)
    assert "\x1b" not in shown.output
    assert "\x07" not in shown.output
    assert shown.output.splitlines()[0] == "x?]0;pwn?y"


def test_a_long_email_is_cut(idp: FakeIdp) -> None:
    store = MemoryStore()
    store.set(CLIENT_ID, Tokens("a", None, time.time() + 600, "e" * 5000, "s").dump())
    shown = runner.invoke(app, ["whoami", "--client-id", CLIENT_ID], obj=store)
    assert len(shown.output.splitlines()[0]) == 200


def broken_store(tmp_path: Path) -> str:
    return str(tmp_path / "file" / "auth")


def test_a_store_that_cannot_be_used_is_a_message_for_every_command(
    idp: FakeIdp, tmp_path: Path
) -> None:
    (tmp_path / "file").write_text("not a directory")
    where = ["--auth-dir", broken_store(tmp_path), "--client-id", CLIENT_ID]
    for command in (["whoami"], ["logout", "--auth-url", idp.url]):
        result = runner.invoke(app, [*command, *where])
        assert isinstance(result.exception, SystemExit), result.output
        assert result.exit_code == 2
        assert "Traceback" not in result.output
    with Browser():
        args = ["login", "--auth-url", idp.url, "--issuer", idp.issuer, "--port", "0"]
        stored = runner.invoke(app, [*args, "--no-browser", *where])
    assert isinstance(stored.exception, SystemExit), stored.output
    assert stored.exit_code == 2
    assert "could not store the login" in stored.output


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only directory")
def test_a_read_only_parent_is_a_message_not_a_traceback(idp: FakeIdp, tmp_path: Path) -> None:
    parent = tmp_path / "ro"
    parent.mkdir(mode=0o500)
    with Browser():
        result = runner.invoke(
            app,
            [
                *("login", "--auth-url", idp.url, "--issuer", idp.issuer),
                *("--client-id", CLIENT_ID, "--port", "0", "--no-browser"),
                *("--auth-dir", str(parent / "auth")),
            ],
        )
    parent.chmod(0o700)
    assert isinstance(result.exception, SystemExit), result.output
    assert result.exit_code == 2
    assert "could not store the login" in result.output


@pytest.mark.parametrize(
    "bad", ["http://example.com", "not a url", "https://u@host.example", "ftp://x"]
)
def test_logout_with_an_unusable_url_still_removes_the_login(
    idp: FakeIdp, auth_directory: Path, bad: str
) -> None:
    file = file_login(idp, auth_directory)
    result = runner.invoke(app, ["logout", "--auth-url", bad, "--client-id", CLIENT_ID])
    assert result.exit_code == 0, result.output
    assert "warning" in result.output
    assert "logged out" in result.output
    assert not file.exists()
    assert idp.revoke_requests == []


@pytest.mark.parametrize(
    "raw",
    [
        "Infinity",
        "-Infinity",
        "NaN",
        "1e999",
        "true",
        "false",
        "0",
        "-5",
        '"3600"',
        "[]",
        "1" + "0" * 400,
    ],
)
def test_an_unusable_expires_in_is_refused(idp: FakeIdp, raw: str) -> None:
    idp.expires_in_raw = raw
    store = MemoryStore()
    result = login(idp, store)
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output
    assert store.entries == {}


def test_the_stored_expiry_is_the_sooner_of_expires_in_and_the_token_exp(idp: FakeIdp) -> None:
    soon = int(time.time()) + 120
    idp.access_overrides = {"exp": soon}
    store = MemoryStore()
    assert login(idp, store).exit_code == 0
    stored = Tokens.load(store.get(CLIENT_ID))
    assert stored is not None
    assert stored.expires_at == soon

    other = MemoryStore()
    idp.access_overrides = {}
    idp.expires_in = 100
    assert login(idp, other).exit_code == 0
    shorter = Tokens.load(other.get(CLIENT_ID))
    assert shorter is not None
    assert time.time() + 90 < shorter.expires_at <= time.time() + 101


@pytest.mark.parametrize(
    "value",
    [
        "NaN",
        "Infinity",
        "-Infinity",
        "1e999",
        "1" + "0" * 400,
        "true",
        '"soon"',
        "null",
        "[1]",
        "-1",
        "1e18",
        "253402300800",
    ],
)
def test_whoami_refuses_an_unusable_stored_expiry_without_crashing(value: str) -> None:
    store = MemoryStore()
    raw = (
        '{"access_token": "a", "refresh_token": null, "expires_at": '
        + value
        + ', "email": "me@example.com", "sub": "s"}'
    )
    store.set(CLIENT_ID, raw)
    result = runner.invoke(app, ["whoami", "--client-id", CLIENT_ID], obj=store)
    assert isinstance(result.exception, SystemExit), result.output
    assert result.exit_code == 1
    assert "unusable expiry" in result.output


def test_a_revoke_answer_of_nested_brackets_still_leaves_no_login(
    idp: FakeIdp, auth_directory: Path
) -> None:
    file = file_login(idp, auth_directory)
    idp.revoke_raw = b"[" * (60 * 1024)
    result = runner.invoke(app, logout_args(idp))
    assert result.exit_code == 0, result.output
    assert "unreadable answer" in result.output
    assert not file.exists()
    assert len(idp.revoke_requests) == 1


def test_a_revoke_that_raises_anything_still_removes_the_login(
    idp: FakeIdp, auth_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_cli import login_commands

    file = file_login(idp, auth_directory)

    def explode(*_: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(login_commands, "revoke", explode)
    result = runner.invoke(app, logout_args(idp))
    assert result.exit_code == 0, result.output
    assert "boom" in result.output
    assert not file.exists()

import os
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fake_github import (
    APP_ID,
    HEAD_SHA,
    TOKEN,
    FakeGitHub,
    Reply,
    private_pem,
)

from relay_publish.github_app import (
    API_VARIABLE,
    APP_ID_VARIABLE,
    KEY_FILE_VARIABLE,
    AppConfig,
    AppSession,
    GitHubApp,
    app_jwt,
    configuration,
    installation_token,
    read_key,
)
from relay_publish.publish import Found, PublishError, PullState
from relay_publish.transport import Api, ApiError

REPOSITORY = "sean-reid/relay"
BRANCH = "relay/run-abcd1234"


def _no_secret_in(text: str, github: FakeGitHub) -> None:
    assert TOKEN not in text
    for credential in github.authorizations:
        assert credential
        assert credential not in text


def test_a_token_is_minted_for_one_repository_with_two_permissions(
    github: FakeGitHub, config: AppConfig
) -> None:
    assert installation_token(config, REPOSITORY) == TOKEN
    lookup, mint = github.requests
    assert (lookup.method, lookup.path) == ("GET", f"/repos/{REPOSITORY}/installation")
    assert (mint.method, mint.path) == ("POST", "/app/installations/77/access_tokens")
    assert github.minted == [
        {"repositories": ["relay"], "permissions": {"contents": "write", "pull_requests": "write"}}
    ]
    for seen in (lookup, mint):
        assert seen.headers["accept"] == "application/vnd.github+json"
        assert seen.headers["x-github-api-version"] == "2022-11-28"
        assert seen.headers["user-agent"] == "relay"


def test_the_jwt_is_signed_with_the_key_and_backdated(github: FakeGitHub) -> None:
    token = app_jwt(APP_ID, private_pem(github.key), now=time.time())
    assert github.verify(f"Bearer {token}") == ""
    assert FakeGitHub().verify(f"Bearer {token}") != ""
    assert github.verify(f"Bearer {app_jwt('999', private_pem(github.key))}") != ""
    stale = app_jwt(APP_ID, private_pem(github.key), now=time.time() - 3600)
    assert github.verify(f"Bearer {stale}") != ""


def test_a_repository_without_the_app_is_named_in_the_refusal(
    github: FakeGitHub, config: AppConfig
) -> None:
    with pytest.raises(PublishError, match="not installed on sean-reid/other") as refused:
        installation_token(config, "sean-reid/other")
    _no_secret_in(str(refused.value), github)
    assert not github.minted


def test_a_token_is_not_minted_with_the_wrong_key(
    github: FakeGitHub, config: AppConfig, tmp_path: Path
) -> None:
    wrong = FakeGitHub()
    config.key_file.write_bytes(private_pem(wrong.key))
    with pytest.raises(PublishError, match="401") as refused:
        installation_token(config, REPOSITORY)
    _no_secret_in(str(refused.value), github)
    assert len(github.requests) == 1


def test_a_missing_key_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PublishError, match=KEY_FILE_VARIABLE) as refused:
        read_key(tmp_path / "nowhere.pem")
    assert "does not exist" in str(refused.value)


def test_a_symlinked_key_file_is_refused(config: AppConfig, tmp_path: Path) -> None:
    link = tmp_path / "link.pem"
    link.symlink_to(config.key_file)
    with pytest.raises(PublishError, match="symlink"):
        read_key(link)


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660, 0o700])
def test_a_key_file_beyond_0600_is_refused(config: AppConfig, mode: int) -> None:
    config.key_file.chmod(mode)
    with pytest.raises(PublishError, match="chmod 600") as refused:
        read_key(config.key_file)
    assert f"{mode:04o}" in str(refused.value)


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_an_owner_only_key_file_is_read(config: AppConfig, mode: int) -> None:
    config.key_file.chmod(mode)
    assert read_key(config.key_file).startswith(b"-----BEGIN PRIVATE KEY-----")


def test_a_file_that_is_not_a_key_is_refused_without_quoting_it(
    github: FakeGitHub, config: AppConfig
) -> None:
    config.key_file.write_bytes(b"super-secret-garbage")
    with pytest.raises(PublishError, match="PEM") as refused:
        installation_token(config, REPOSITORY)
    assert "super-secret" not in str(refused.value)
    assert not github.requests


def test_the_configuration_names_both_variables_when_one_is_missing() -> None:
    for env in ({}, {APP_ID_VARIABLE: "1"}, {KEY_FILE_VARIABLE: "/k"}):
        with pytest.raises(PublishError) as refused:
            configuration(env)
        message = str(refused.value)
        assert APP_ID_VARIABLE in message
        assert KEY_FILE_VARIABLE in message
        assert "--as owner" in message


def test_the_configuration_reads_the_environment_and_the_api_override() -> None:
    plain = configuration({APP_ID_VARIABLE: "9", KEY_FILE_VARIABLE: "/k.pem"})
    assert (plain.app_id, plain.key_file, plain.api) == (
        "9",
        Path("/k.pem"),
        "https://api.github.com",
    )
    local = configuration(
        {APP_ID_VARIABLE: "9", KEY_FILE_VARIABLE: "/k.pem", API_VARIABLE: "http://127.0.0.1:1/"}
    )
    assert local.api == "http://127.0.0.1:1"


def test_a_session_contacts_github_only_when_it_is_used(
    github: FakeGitHub, config: AppConfig
) -> None:
    session = AppSession(REPOSITORY, config)
    assert not github.requests
    assert session.find(REPOSITORY, BRANCH, "main") == ()
    assert session.token() == TOKEN
    assert len(github.minted) == 1
    session.close()


def test_find_maps_open_merged_and_closed_and_ranks_them(
    github: FakeGitHub,
) -> None:
    closed = github.plant(REPOSITORY, BRANCH, "main", "closed", "c" * 40)
    merged = github.plant(REPOSITORY, BRANCH, "main", "closed", "b" * 40, merged=True)
    opened = github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    github.plant(REPOSITORY, "relay/other", "main", "open", "d" * 40)
    pulls = GitHubApp(TOKEN, github.url)
    assert pulls.find(REPOSITORY, BRANCH, "main") == (
        Found(opened, PullState.OPEN, "a" * 40),
        Found(merged, PullState.MERGED, "b" * 40),
        Found(closed, PullState.CLOSED, "c" * 40),
    )
    (request,) = github.requests
    assert parse_qs(urlsplit(request.path).query) == {
        "head": ["sean-reid:relay/run-abcd1234"],
        "base": ["main"],
        "state": ["all"],
        "per_page": ["100"],
    }
    assert request.authorization == f"Bearer {TOKEN}"


def test_find_follows_every_page(github: FakeGitHub) -> None:
    github.page_size = 2
    urls = [github.plant(REPOSITORY, BRANCH, "main", "open", f"{n:040d}") for n in range(5)]
    found = GitHubApp(TOKEN, github.url).find(REPOSITORY, BRANCH, "main")
    assert [pull.url for pull in found] == urls
    assert len(github.requests) == 3


def test_find_does_not_follow_a_link_off_the_api(github: FakeGitHub) -> None:
    github.page_size = 1
    github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    github.plant(REPOSITORY, BRANCH, "main", "open", "b" * 40)
    pulls = GitHubApp(TOKEN, "http://localhost:" + github.url.rsplit(":", 1)[1])
    with pytest.raises(PublishError, match="outside its API"):
        pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.requests) == 1


def test_open_returns_the_html_url_and_sends_the_pull_request(github: FakeGitHub) -> None:
    url = GitHubApp(TOKEN, github.url).open(REPOSITORY, BRANCH, "main", "A title", "A body\n")
    assert url == f"https://github.test/{REPOSITORY}/pull/1"
    (request,) = github.requests
    assert request.body == {"title": "A title", "head": BRANCH, "base": "main", "body": "A body\n"}
    assert github.pulls[0]["head"]["sha"] == HEAD_SHA


def test_a_body_past_githubs_limit_is_refused_with_its_own_reason_and_no_route(
    github: FakeGitHub,
) -> None:
    with pytest.raises(ApiError) as refused:
        GitHubApp(TOKEN, github.url).open(REPOSITORY, BRANCH, "main", "A title", "x" * 65_537)
    assert refused.value.status == 422
    assert str(refused.value) == (
        "GitHub refused to open the pull request (422): "
        "body is too long (maximum is 65536 characters)"
    )
    assert github.pulls == []
    GitHubApp(TOKEN, github.url).open(REPOSITORY, BRANCH, "main", "A title", "x" * 65_536)


def test_a_422_without_reasons_keeps_githubs_message(github: FakeGitHub) -> None:
    github.script(Reply(422, "Validation Failed"))
    with pytest.raises(ApiError) as refused:
        GitHubApp(TOKEN, github.url).open(REPOSITORY, BRANCH, "main", "A title", "A body\n")
    assert "422: Validation Failed" in str(refused.value)


def test_a_refusal_names_the_request_but_not_the_route(github: FakeGitHub) -> None:
    github.script(Reply(404, "Not Found"))
    with pytest.raises(ApiError) as refused:
        GitHubApp(TOKEN, github.url).pull(REPOSITORY, 1)
    assert str(refused.value).startswith("GitHub refused the GET request with 404: Not Found")
    assert "/repos" not in str(refused.value)


def test_a_rate_limit_is_retried_once_after_retry_after(github: FakeGitHub) -> None:
    waited: list[float] = []
    github.script(Reply(403, "rate limit exceeded", {"Retry-After": "3"}))
    pulls = GitHubApp(TOKEN, github.url, sleep=waited.append)
    assert pulls.find(REPOSITORY, BRANCH, "main") == ()
    assert waited == [3.0]
    assert len(github.requests) == 2


def test_a_second_rate_limit_is_an_error_and_is_not_retried_again(github: FakeGitHub) -> None:
    waited: list[float] = []
    github.script(*[Reply(429, "slow down", {"Retry-After": "1"})] * 3)
    pulls = GitHubApp(TOKEN, github.url, sleep=waited.append)
    with pytest.raises(PublishError, match="429: slow down") as refused:
        pulls.find(REPOSITORY, BRANCH, "main")
    assert waited == [1.0]
    assert len(github.requests) == 2
    _no_secret_in(str(refused.value), github)


@pytest.mark.parametrize(
    "reply",
    [
        Reply(401, "Bad credentials", {"Retry-After": "1"}),
        Reply(403, "Resource not accessible by integration"),
        Reply(500, "boom", {"Retry-After": "1"}),
        Reply(429, "slow down", {"Retry-After": "3600"}),
    ],
)
def test_nothing_but_a_rate_limit_with_a_short_retry_after_is_retried(
    github: FakeGitHub, reply: Reply
) -> None:
    waited: list[float] = []
    github.script(reply)
    pulls = GitHubApp(TOKEN, github.url, sleep=waited.append)
    with pytest.raises(PublishError, match=str(reply.status)) as refused:
        pulls.find(REPOSITORY, BRANCH, "main")
    assert waited == []
    assert len(github.requests) == 1
    assert reply.message in str(refused.value)
    _no_secret_in(str(refused.value), github)


def test_an_unreachable_api_is_an_error_without_the_token() -> None:
    pulls = GitHubApp(TOKEN, "http://127.0.0.1:1", sleep=lambda _: None)
    with pytest.raises(PublishError, match="could not be reached") as refused:
        pulls.find(REPOSITORY, BRANCH, "main")
    assert TOKEN not in str(refused.value)


def test_a_primary_rate_limit_waits_for_the_reset_and_retries_once(github: FakeGitHub) -> None:
    waited: list[float] = []
    reset = str(int(time.time()) + 2)
    github.script(
        Reply(403, "API limit", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset})
    )
    pulls = GitHubApp(TOKEN, github.url, sleep=waited.append)
    assert pulls.find(REPOSITORY, BRANCH, "main") == ()
    assert len(waited) == 1
    assert 0 <= waited[0] <= 3
    assert len(github.requests) == 2


def test_a_reset_that_is_far_off_is_not_waited_for(github: FakeGitHub) -> None:
    waited: list[float] = []
    reset = str(int(time.time()) + 3600)
    github.script(
        Reply(403, "API limit", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset})
    )
    pulls = GitHubApp(TOKEN, github.url, sleep=waited.append)
    with pytest.raises(PublishError, match="403"):
        pulls.find(REPOSITORY, BRANCH, "main")
    assert waited == []


def test_a_repeating_next_link_stops_at_the_page_cap(github: FakeGitHub) -> None:
    github.endless = True
    github.page_size = 1
    github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    with pytest.raises(PublishError, match="more than 50 pages"):
        GitHubApp(TOKEN, github.url).find(REPOSITORY, BRANCH, "main")
    assert len(github.requests) == 50


def test_branch_names_are_encoded_in_the_query(github: FakeGitHub) -> None:
    base = "release&state=open#x"
    url = github.plant(REPOSITORY, BRANCH, base, "open", "a" * 40)
    found = GitHubApp(TOKEN, github.url).find(REPOSITORY, BRANCH, base)
    assert [pull.url for pull in found] == [url]
    query = urlsplit(github.requests[0].path).query
    assert "&state=open" not in query
    assert "#" not in query


@pytest.mark.parametrize("status", [403, 422])
def test_a_refused_mint_says_the_app_lacks_write_permission(
    github: FakeGitHub, config: AppConfig, status: int
) -> None:
    github.refusals["access_tokens"] = Reply(status, "Resource not accessible")
    with pytest.raises(PublishError, match="lacks Contents or Pull requests write") as refused:
        installation_token(config, REPOSITORY)
    assert REPOSITORY in str(refused.value)
    _no_secret_in(str(refused.value), github)


def test_a_rate_limited_mint_is_not_called_a_permission_problem(
    github: FakeGitHub, config: AppConfig
) -> None:
    github.refusals["access_tokens"] = Reply(403, "API rate limit exceeded")
    with pytest.raises(PublishError, match="rate limit") as refused:
        installation_token(config, REPOSITORY)
    assert "lacks" not in str(refused.value)


@pytest.mark.parametrize("suffix", ["installation", "access_tokens"])
def test_a_renamed_repository_is_named_in_the_refusal(
    github: FakeGitHub, config: AppConfig, suffix: str
) -> None:
    github.refusals[suffix] = Reply(301, "Moved Permanently")
    with pytest.raises(PublishError, match="moved or been renamed") as refused:
        installation_token(config, REPOSITORY)
    assert REPOSITORY in str(refused.value)
    _no_secret_in(str(refused.value), github)


def test_a_key_owned_by_another_user_is_refused(
    config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(config.key_file).st_uid + 1)
    with pytest.raises(PublishError, match="owned by another user"):
        read_key(config.key_file)


def test_a_directory_and_an_oversized_file_are_not_keys(tmp_path: Path, config: AppConfig) -> None:
    with pytest.raises(PublishError, match="not a regular file"):
        read_key(tmp_path)
    config.key_file.write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(PublishError, match="not a key"):
        read_key(config.key_file)


def record_closes(monkeypatch: pytest.MonkeyPatch, opened: list[int]) -> list[int]:
    """The descriptors in `opened` that this thread calls os.close on, in order."""
    closed: list[int] = []
    real_close = os.close
    mine = threading.get_ident()

    def closing(descriptor: int) -> None:
        if threading.get_ident() == mine and descriptor in opened:
            closed.append(descriptor)
        real_close(descriptor)

    monkeypatch.setattr(os, "close", closing)
    return closed


def test_closes_on_other_threads_are_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []
    closed = record_closes(monkeypatch, opened)
    path = tmp_path / "other"
    path.write_bytes(b"x")

    def elsewhere() -> None:
        descriptor = os.open(path, os.O_RDONLY)
        opened.append(descriptor)
        os.close(descriptor)

    worker = threading.Thread(target=elsewhere)
    worker.start()
    worker.join()
    assert len(opened) == 1
    assert closed == []


def test_the_checks_read_the_descriptor_not_the_path(
    config: AppConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = config.key_file.read_bytes()
    loose = tmp_path / "loose.pem"
    loose.write_bytes(b"swapped after the open")
    loose.chmod(0o644)
    real_open = os.open
    opened: list[int] = []
    mine = threading.get_ident()

    def swapping(path: Path, flags: int, *args: int) -> int:
        descriptor = real_open(path, flags, *args)
        if threading.get_ident() == mine:
            opened.append(descriptor)
            os.replace(loose, path)
        return descriptor

    inspected: list[int] = []
    real_fstat = os.fstat

    def recording(descriptor: int) -> os.stat_result:
        if threading.get_ident() == mine:
            inspected.append(descriptor)
        return real_fstat(descriptor)

    closed = record_closes(monkeypatch, opened)
    monkeypatch.setattr(os, "open", swapping)
    monkeypatch.setattr(os, "fstat", recording)
    assert read_key(config.key_file) == original
    assert inspected == opened
    assert closed == opened


def test_the_descriptor_is_closed_when_a_check_refuses(
    config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.key_file.chmod(0o644)
    opened: list[int] = []
    real_open = os.open

    mine = threading.get_ident()

    def recording(path: Path, flags: int, *args: int) -> int:
        descriptor = real_open(path, flags, *args)
        if threading.get_ident() == mine:
            opened.append(descriptor)
        return descriptor

    closed = record_closes(monkeypatch, opened)
    monkeypatch.setattr(os, "open", recording)
    with pytest.raises(PublishError, match="chmod 600"):
        read_key(config.key_file)
    assert len(opened) == 1
    assert closed == opened


def test_a_password_protected_key_is_refused_without_the_password(
    github: FakeGitHub, config: AppConfig
) -> None:
    encrypted = github.key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"hunter2-passphrase"),
    )
    config.key_file.write_bytes(encrypted)
    with pytest.raises(PublishError, match="unencrypted") as refused:
        installation_token(config, REPOSITORY)
    assert "hunter2" not in str(refused.value)
    assert not github.requests


def test_a_key_that_is_not_rsa_is_refused(github: FakeGitHub, config: AppConfig) -> None:
    other = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    config.key_file.write_bytes(other)
    with pytest.raises(PublishError, match="RSA"):
        installation_token(config, REPOSITORY)
    assert not github.requests


@pytest.mark.parametrize("base", ["not a url", "ftp://example.com", "http://", "/relative"])
def test_a_malformed_api_base_is_refused_by_name(base: str) -> None:
    with pytest.raises(PublishError, match=API_VARIABLE):
        configuration({APP_ID_VARIABLE: "1", KEY_FILE_VARIABLE: "/k", API_VARIABLE: base})


@pytest.mark.parametrize("base", ["http://[::1", "http://exa mple.com", "http://127.0.0.1:99999"])
def test_an_api_base_the_http_client_rejects_is_a_fixed_message(base: str) -> None:
    pulls = GitHubApp(TOKEN, base, sleep=lambda _: None)
    with pytest.raises(PublishError, match=r"could not be reached \(\w+\)") as refused:
        pulls.find(REPOSITORY, BRANCH, "main")
    assert TOKEN not in str(refused.value)


@pytest.mark.parametrize("hint", ["9" * 400, "²", "12345678901", "-3", "1.5", ""])
@pytest.mark.parametrize("header", ["Retry-After", "X-RateLimit-Reset"])
def test_a_wait_hint_that_is_not_ten_ascii_digits_is_no_hint(
    github: FakeGitHub, header: str, hint: str
) -> None:
    waited: list[float] = []
    headers = {header: hint, "X-RateLimit-Remaining": "0"}
    github.script(Reply(403, "API rate limit exceeded", headers))
    pulls = GitHubApp(TOKEN, github.url, sleep=waited.append)
    with pytest.raises(PublishError, match="403"):
        pulls.find(REPOSITORY, BRANCH, "main")
    assert waited == []
    assert len(github.requests) == 1


def test_a_rate_limited_mint_with_a_long_wait_is_not_a_permission_problem(
    github: FakeGitHub, config: AppConfig
) -> None:
    limit = {"X-RateLimit-Remaining": "0", "Retry-After": "3600"}
    github.refusals["access_tokens"] = Reply(403, "Slow down", limit)
    with pytest.raises(PublishError, match="403") as refused:
        installation_token(config, REPOSITORY)
    assert "lacks" not in str(refused.value)
    assert "Slow down" in str(refused.value)
    assert len(github.minted) == 0


def test_a_fifo_at_the_key_path_is_refused_without_hanging(tmp_path: Path) -> None:
    fifo = tmp_path / "key.pem"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(PublishError, match="not a regular file"):
        read_key(fifo)


def _hostile(base: str) -> dict[str, str]:
    host = base.removeprefix("http://")
    port = int(host.rpartition(":")[2])
    return {
        "userinfo": f"http://{host}@evil.example/x",
        "host prefix": f"http://{host.partition(':')[0]}.evil.example:{port}/x",
        "port suffix": f"{base}.evil.example/x",
        "other port": f"http://127.0.0.1:{port + 1}/x",
        "uppercase scheme, other host": "HTTP://EVIL.EXAMPLE/x",
        "dot segments": f"{base}/api/../../evil",
        "encoded slash in userinfo": f"http://{host}%2f@evil.example/x",
        "encoded slash before host": f"http://evil.example%2f{host}/x",
        "encoded slash after host": f"{base}%2fapi/x",
        "encoded dots": f"{base}/api/%2e%2e/evil",
        "encoded slash after dots": f"{base}/api/..%2fevil",
        "uppercase encoded dots": f"{base}/api/%2E%2E/evil",
        "encoded backslash": f"{base}/api/x%5cevil",
        "literal backslash": f"{base}/api/x\\evil",
        "double encoded dots": f"{base}/api/%252e%252e/evil",
        "double encoded slash": f"{base}/api/x%252fevil",
        "double encoded backslash": f"{base}/api/x%255cevil",
        "single dot segment": f"{base}/api/./x",
        "sibling path": f"{base}/apix/x",
        "base path itself": f"{base}/api",
    }


@pytest.mark.parametrize("name", list(_hostile("http://127.0.0.1:1")))
def test_an_absolute_url_outside_the_api_is_refused_before_anything_is_sent(
    github: FakeGitHub, name: str
) -> None:
    api = Api(f"{github.url}/api", TOKEN, sleep=lambda _: None)
    with pytest.raises(PublishError, match="outside its API; nothing was sent"):
        api.send("GET", _hostile(github.url)[name])
    assert github.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/../evil",
        "/x/../../evil",
        "/%2e%2e/evil",
        "/..%2fevil",
        "/%2E%2E/evil",
        "/x%5cevil",
        "/x\\evil",
        "/%252e%252e/evil",
        "/x%252fevil",
        "/./x",
        "/x/..",
    ],
)
def test_a_relative_path_that_climbs_out_or_hides_a_dot_is_refused_before_anything_is_sent(
    github: FakeGitHub, path: str
) -> None:
    api = Api(f"{github.url}/api", TOKEN, sleep=lambda _: None)
    with pytest.raises(PublishError, match="outside its API; nothing was sent"):
        api.send("GET", path)
    assert github.requests == []


def test_every_path_the_client_builds_passes_the_check_with_or_without_a_base_path(
    github: FakeGitHub, config: AppConfig
) -> None:
    github.page_size = 2
    for number in range(5):
        github.plant(REPOSITORY, BRANCH, "main", "open", f"{number:040d}")
    session = AppSession(REPOSITORY, config, sleep=lambda _: None)
    session.find(REPOSITORY, BRANCH, "main")
    session.pull(REPOSITORY, 1)
    session.open(REPOSITORY, "relay/another-branch", "main", "A title", "")
    paths = {seen.path for seen in github.requests}
    assert len(paths) >= 6
    assert any("/installation" in path for path in paths)
    assert any("access_tokens" in path for path in paths)
    for base in (github.url, f"{github.url}/api"):
        api = Api(base, TOKEN)
        for path in paths:
            assert api._target(path) == f"{base}{path}"

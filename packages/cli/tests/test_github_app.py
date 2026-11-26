import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fake_github import (
    APP_ID,
    HEAD_SHA,
    TOKEN,
    FakeGitHub,
    Reply,
    private_pem,
)

from relay_cli.github_app import (
    API_VARIABLE,
    APP_ID_VARIABLE,
    KEY_FILE_VARIABLE,
    AppConfig,
    GitHubApp,
    app_jwt,
    configuration,
    installation_token,
    read_key,
    sign_in,
)
from relay_cli.publish import Found, PublishError, PullState

REPOSITORY = "sean-reid/relay"
BRANCH = "relay/run-abcd1234"


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    fake.installed.add(REPOSITORY)
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def config(github: FakeGitHub, tmp_path: Path) -> AppConfig:
    key = tmp_path / "app.pem"
    key.write_bytes(private_pem(github.key))
    key.chmod(0o600)
    return AppConfig(APP_ID, key, github.url)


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


def test_sign_in_returns_the_token_and_a_working_client(
    github: FakeGitHub, config: AppConfig
) -> None:
    env = {
        APP_ID_VARIABLE: APP_ID,
        KEY_FILE_VARIABLE: str(config.key_file),
        API_VARIABLE: github.url,
    }
    token, pulls = sign_in(REPOSITORY, env)
    assert token == TOKEN
    assert pulls.find(REPOSITORY, BRANCH, "main") == ()
    pulls.close()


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
    assert "head=sean-reid:relay/run-abcd1234" in request.path
    assert "state=all" in request.path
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
    pulls = GitHubApp(TOKEN, "http://127.0.0.1:1")
    with pytest.raises(PublishError, match="could not be reached") as refused:
        pulls.find(REPOSITORY, BRANCH, "main")
    assert TOKEN not in str(refused.value)

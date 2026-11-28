import pytest
from fake_github import TOKEN, FakeGitHub, Reply

from relay_publish.appconfig import AppConfig
from relay_publish.github_app import AppSession
from relay_publish.publish import PublishError

REPOSITORY = "sean-reid/relay"
BRANCH = "relay/run-abcd1234"


def session(github: FakeGitHub, config: AppConfig) -> AppSession:
    clock = github.clock
    return AppSession(REPOSITORY, config, clock.sleep, wall=clock.wall)


def app_credentials(github: FakeGitHub) -> list[str]:
    """The JWT sent on each request that the App itself, not an installation, answers."""
    app_paths = (f"/repos/{REPOSITORY}/installation", "/app/")
    return [seen.authorization for seen in github.requests if seen.path.startswith(app_paths)]


def test_one_token_serves_many_requests(github: FakeGitHub, config: AppConfig) -> None:
    pulls = session(github, config)
    for _ in range(5):
        pulls.find(REPOSITORY, BRANCH, "main")
    assert pulls.token() == TOKEN
    assert len(github.minted) == 1
    assert len(app_credentials(github)) == 2


def test_a_new_token_is_minted_five_minutes_before_expiry(
    github: FakeGitHub, config: AppConfig
) -> None:
    pulls = session(github, config)
    pulls.find(REPOSITORY, BRANCH, "main")
    github.clock.advance(3600 - 301)
    pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 1
    github.clock.advance(2)
    pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 2
    assert github.authorizations[-1] == f"{TOKEN}_2"
    assert pulls.token() == f"{TOKEN}_2"


def test_the_expiry_comes_from_the_reply_not_from_an_assumed_hour(
    github: FakeGitHub, config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fake_github.TOKEN_LIFETIME", 900)
    pulls = session(github, config)
    pulls.find(REPOSITORY, BRANCH, "main")
    github.clock.advance(599)
    pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 1
    github.clock.advance(2)
    pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 2


def test_the_app_jwt_is_reused_until_near_its_own_expiry(
    github: FakeGitHub, config: AppConfig
) -> None:
    pulls = session(github, config)
    pulls.find(REPOSITORY, BRANCH, "main")
    github.revoke(TOKEN)
    github.clock.advance(60)
    pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 2
    assert len(set(app_credentials(github))) == 1
    github.revoke(f"{TOKEN}_2")
    github.clock.advance(500)
    pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 3
    assert len(set(app_credentials(github))) == 2


def test_a_revoked_token_causes_exactly_one_re_mint(github: FakeGitHub, config: AppConfig) -> None:
    pulls = session(github, config)
    pulls.find(REPOSITORY, BRANCH, "main")
    github.revoke(TOKEN)
    assert pulls.find(REPOSITORY, BRANCH, "main") == ()
    assert len(github.minted) == 2
    assert github.authorizations[-4] == TOKEN
    assert github.authorizations[-1] == f"{TOKEN}_2"
    pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 2


def test_a_second_401_is_an_error_after_one_re_mint(github: FakeGitHub, config: AppConfig) -> None:
    pulls = session(github, config)
    pulls.find(REPOSITORY, BRANCH, "main")
    github.refusals["pulls"] = Reply(401, "Bad credentials")
    with pytest.raises(PublishError, match="401"):
        pulls.find(REPOSITORY, BRANCH, "main")
    assert len(github.minted) == 2
    pulls_requests = [
        seen for seen in github.requests if seen.path.startswith("/repos/sean-reid/relay/pulls")
    ]
    assert len(pulls_requests) == 3


def test_no_token_appears_in_a_repr_or_an_error(github: FakeGitHub, config: AppConfig) -> None:
    pulls = session(github, config)
    pulls.find(REPOSITORY, BRANCH, "main")
    internals = (pulls, pulls._tokens, pulls._pulls(), pulls._pulls()._api)
    text = " ".join(repr(each) for each in internals)
    github.script(Reply(500, "boom"), Reply(403, "forbidden"))
    errors: list[str] = []
    for _ in range(2):
        with pytest.raises(PublishError) as refused:
            pulls.find(REPOSITORY, BRANCH, "main")
        errors.append(str(refused.value))
    github.refusals["access_tokens"] = Reply(500, "mint failed")
    github.revoke(TOKEN)
    with pytest.raises(PublishError) as refused:
        pulls.find(REPOSITORY, BRANCH, "main")
    errors.append(str(refused.value))
    secrets = {credential.removeprefix("Bearer ") for credential in github.authorizations}
    assert TOKEN in secrets
    assert len(secrets) == 2
    for secret in secrets:
        assert secret not in text
        assert all(secret not in error for error in errors)

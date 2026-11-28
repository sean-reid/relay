import pytest
from fake_github import TOKEN, FakeGitHub, Reply

from relay_publish.github_app import GitHubApp
from relay_publish.transport import MAX_RETRY_AFTER_SECONDS, ApiError

REPOSITORY = "sean-reid/relay"
BRANCH = "relay/run-abcd1234"


def client(github: FakeGitHub) -> GitHubApp:
    clock = github.clock
    return GitHubApp(TOKEN, github.url, clock.sleep, wall=clock.wall)


def refused(github: FakeGitHub) -> ApiError:
    with pytest.raises(ApiError) as error:
        client(github).find(REPOSITORY, BRANCH, "main")
    return error.value


def test_a_long_retry_after_is_reported_and_not_slept(github: FakeGitHub) -> None:
    github.script(Reply(429, "slow down", {"Retry-After": "1800"}))
    error = refused(github)
    assert (error.status, error.rate_limited, error.retry_after) == (429, True, 1800.0)
    assert len(github.requests) == 1
    assert github.clock.slept == []


def test_a_short_retry_after_is_slept_once_and_retried(github: FakeGitHub) -> None:
    github.script(Reply(403, "API rate limit exceeded", {"Retry-After": "4"}))
    assert client(github).find(REPOSITORY, BRANCH, "main") == ()
    assert github.clock.slept == [4.0]
    assert len(github.requests) == 2


def test_the_wait_at_the_limit_is_retried_and_one_past_it_is_not(github: FakeGitHub) -> None:
    limit = int(MAX_RETRY_AFTER_SECONDS)
    github.script(Reply(429, "slow", {"Retry-After": str(limit)}))
    client(github).find(REPOSITORY, BRANCH, "main")
    assert github.clock.slept == [float(limit)]
    github.script(Reply(429, "slow", {"Retry-After": str(limit + 1)}))
    assert refused(github).retry_after == limit + 1
    assert github.clock.slept == [float(limit)]


def test_a_second_limit_after_the_retry_carries_its_own_wait(github: FakeGitHub) -> None:
    github.script(
        Reply(429, "slow", {"Retry-After": "2"}), Reply(429, "slow", {"Retry-After": "900"})
    )
    error = refused(github)
    assert error.retry_after == 900.0
    assert github.clock.slept == [2.0]
    assert len(github.requests) == 2


def test_the_reset_header_gives_the_wait_when_the_quota_is_spent(github: FakeGitHub) -> None:
    reset = int(github.clock.wall()) + 900
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}
    github.script(Reply(403, "API rate limit exceeded", headers))
    error = refused(github)
    assert error.rate_limited
    assert error.retry_after is not None
    assert 899 <= error.retry_after <= 901
    assert len(github.requests) == 1


def test_a_secondary_limit_is_treated_like_any_other(github: FakeGitHub) -> None:
    message = "You have exceeded a secondary rate limit. Please wait a few minutes."
    github.script(Reply(403, message, {"retry-after": "120"}))
    error = refused(github)
    assert (error.rate_limited, error.retry_after) == (True, 120.0)
    github.script(Reply(403, message, {"RETRY-AFTER": "5"}))
    assert client(github).find(REPOSITORY, BRANCH, "main") == ()
    assert github.clock.slept == [5.0]


@pytest.mark.parametrize("hint", ["soon", "1.5", "-3", "", "9" * 30])
def test_a_malformed_hint_is_no_hint(github: FakeGitHub, hint: str) -> None:
    github.script(Reply(429, "slow", {"Retry-After": hint}))
    error = refused(github)
    assert error.rate_limited
    assert error.retry_after is None
    assert github.clock.slept == []


def test_a_refusal_that_is_not_a_rate_limit_has_no_wait(github: FakeGitHub) -> None:
    github.script(Reply(404, "Not Found", {"Retry-After": "5"}))
    error = refused(github)
    assert (error.rate_limited, error.retry_after) == (False, None)


def test_a_403_with_only_retry_after_is_a_rate_limit(github: FakeGitHub) -> None:
    github.script(Reply(403, "Forbidden", {"Retry-After": "7"}))
    assert client(github).find(REPOSITORY, BRANCH, "main") == ()
    assert github.clock.slept == [7.0]
    github.script(Reply(403, "Forbidden", {"Retry-After": "600"}))
    error = refused(github)
    assert (error.status, error.rate_limited, error.retry_after) == (403, True, 600.0)


def test_a_403_with_no_hint_at_all_stays_a_permission_error(github: FakeGitHub) -> None:
    github.script(Reply(403, "Resource not accessible by integration"))
    error = refused(github)
    assert (error.rate_limited, error.retry_after) == (False, None)
    assert github.clock.slept == []
    assert len(github.requests) == 1


def test_a_wait_under_a_second_is_slept_as_a_second(github: FakeGitHub) -> None:
    github.script(Reply(429, "slow", {"Retry-After": "0"}))
    client(github).find(REPOSITORY, BRANCH, "main")
    past = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(github.clock.wall()) - 30)}
    github.script(Reply(403, "API rate limit exceeded", past))
    client(github).find(REPOSITORY, BRANCH, "main")
    assert github.clock.slept == [1.0, 1.0]


def test_the_error_keeps_the_exact_wait_even_when_it_is_under_a_second(
    github: FakeGitHub,
) -> None:
    github.script(*[Reply(429, "slow", {"Retry-After": "0"})] * 2)
    assert refused(github).retry_after == 0.0

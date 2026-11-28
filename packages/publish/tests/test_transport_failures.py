import httpx2
import pytest
from fake_github import TOKEN, FakeGitHub, Reply

from relay_publish.github_app import GitHubApp
from relay_publish.pacing import Pacer
from relay_publish.transport import (
    CONNECT_TIMEOUT_SECONDS,
    TIMEOUT_SECONDS,
    TRANSPORT_BACKOFF_SECONDS,
    Api,
    ApiError,
)

REPOSITORY = "sean-reid/relay"
BRANCH = "relay/run-abcd1234"
DROP = Reply(0)


def client(github: FakeGitHub) -> GitHubApp:
    return GitHubApp(TOKEN, github.url, github.clock.sleep)


def test_one_dropped_connection_is_retried_after_a_short_backoff(github: FakeGitHub) -> None:
    github.script(DROP)
    assert client(github).find(REPOSITORY, BRANCH, "main") == ()
    assert github.clock.slept == [TRANSPORT_BACKOFF_SECONDS]
    assert len(github.requests) == 2


def test_two_dropped_connections_are_retried_with_a_longer_backoff(github: FakeGitHub) -> None:
    github.script(DROP, DROP)
    assert client(github).find(REPOSITORY, BRANCH, "main") == ()
    assert github.clock.slept == [TRANSPORT_BACKOFF_SECONDS, TRANSPORT_BACKOFF_SECONDS * 2]
    assert len(github.requests) == 3


def test_a_third_drop_is_raised_as_unreachable(github: FakeGitHub) -> None:
    github.script(DROP, DROP, DROP)
    with pytest.raises(ApiError, match="could not be reached") as failed:
        client(github).find(REPOSITORY, BRANCH, "main")
    assert (failed.value.unreachable, failed.value.status) == (True, 0)
    assert failed.value.retry_after is None
    assert len(github.requests) == 3
    assert TOKEN not in str(failed.value)


def test_a_refusal_is_not_unreachable(github: FakeGitHub) -> None:
    github.script(Reply(403, "Resource not accessible"))
    with pytest.raises(ApiError) as refused:
        client(github).find(REPOSITORY, BRANCH, "main")
    assert (refused.value.unreachable, refused.value.status) == (False, 403)


def test_a_refused_connection_is_retried_twice_and_is_unreachable() -> None:
    slept: list[float] = []
    pulls = GitHubApp(TOKEN, "http://127.0.0.1:1", slept.append)
    with pytest.raises(ApiError) as failed:
        pulls.find(REPOSITORY, BRANCH, "main")
    assert failed.value.unreachable
    assert len(slept) == 2


def test_a_malformed_base_is_not_retried() -> None:
    slept: list[float] = []
    with pytest.raises(ApiError, match="could not be reached") as failed:
        GitHubApp(TOKEN, "http://[::1", slept.append).find(REPOSITORY, BRANCH, "main")
    assert failed.value.unreachable
    assert slept == []


def test_a_read_timeout_is_retried_and_then_raised(github: FakeGitHub) -> None:
    github.delay = 0.4
    api = Api(github.url, TOKEN, github.clock.sleep)
    api._client.timeout = httpx2.Timeout(0.1)
    with pytest.raises(ApiError, match="ReadTimeout") as failed:
        api.send("GET", f"/repos/{REPOSITORY}/pulls", params={"head": "x:y", "state": "all"})
    assert failed.value.unreachable
    assert len(github.clock.slept) == 2


def test_every_request_has_an_explicit_connect_and_read_timeout() -> None:
    timeout = Api("http://127.0.0.1:1", TOKEN)._client.timeout
    assert timeout.connect == CONNECT_TIMEOUT_SECONDS == 5.0
    assert (timeout.read, timeout.write) == (TIMEOUT_SECONDS, TIMEOUT_SECONDS)
    assert timeout.pool == CONNECT_TIMEOUT_SECONDS


def test_a_post_that_may_have_been_acted_on_is_not_retried(github: FakeGitHub) -> None:
    github.drop_after_create = 1
    with pytest.raises(ApiError) as failed:
        client(github).open(REPOSITORY, BRANCH, "main", "A title", "")
    assert failed.value.unreachable
    posts = [seen for seen in github.requests if seen.method == "POST"]
    assert len(posts) == 1
    assert len(github.pulls) == 1
    assert github.clock.slept == []


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_a_mutating_request_that_gets_no_answer_is_not_retried(
    github: FakeGitHub, method: str
) -> None:
    github.script(DROP)
    api = Api(github.url, TOKEN, github.clock.sleep)
    with pytest.raises(ApiError) as failed:
        api.send(method, f"/repos/{REPOSITORY}/pulls/1", {"state": "closed"})
    assert failed.value.unreachable
    assert len(github.requests) == 1
    assert github.clock.slept == []


def test_a_mutating_request_that_timed_out_reading_is_not_retried(github: FakeGitHub) -> None:
    github.delay = 0.4
    api = Api(github.url, TOKEN, github.clock.sleep)
    api._client.timeout = httpx2.Timeout(0.1)
    with pytest.raises(ApiError, match="ReadTimeout") as failed:
        api.send("POST", f"/repos/{REPOSITORY}/pulls", {"head": "h", "base": "b", "title": "t"})
    assert failed.value.unreachable
    assert github.clock.slept == []


def test_a_mutating_request_that_never_connected_is_still_retried() -> None:
    slept: list[float] = []
    api = Api("http://127.0.0.1:1", TOKEN, slept.append, pacer=Pacer(slept.append, interval=0))
    with pytest.raises(ApiError) as failed:
        api.send("POST", f"/repos/{REPOSITORY}/pulls", {"head": "h", "base": "b", "title": "t"})
    assert failed.value.unreachable
    assert slept == [TRANSPORT_BACKOFF_SECONDS, TRANSPORT_BACKOFF_SECONDS * 2]

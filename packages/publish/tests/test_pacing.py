import threading

import pytest
from fake_github import TOKEN, FakeGitHub

from relay_publish.appconfig import AppConfig
from relay_publish.github_app import AppSession, GitHubApp
from relay_publish.pacing import MIN_MUTATION_INTERVAL_SECONDS, Pacer
from relay_publish.publish import PublishError
from relay_publish.transport import Api

REPOSITORY = "sean-reid/relay"
BRANCH = "relay/run-abcd1234"


def paced(github: FakeGitHub) -> GitHubApp:
    clock = github.clock
    return GitHubApp(TOKEN, github.url, clock.sleep, pacer=Pacer(clock.sleep, clock.monotonic))


def test_two_posts_in_a_row_are_a_second_apart(github: FakeGitHub) -> None:
    pulls = paced(github)
    start = github.clock.monotonic()
    pulls.open(REPOSITORY, "relay/a", "main", "One", "")
    pulls.open(REPOSITORY, "relay/b", "main", "Two", "")
    assert github.clock.slept == [MIN_MUTATION_INTERVAL_SECONDS]
    assert github.clock.monotonic() - start >= 1.0


def test_only_the_remaining_part_of_the_interval_is_waited(github: FakeGitHub) -> None:
    pulls = paced(github)
    pulls.open(REPOSITORY, "relay/a", "main", "One", "")
    github.clock.advance(0.4)
    pulls.open(REPOSITORY, "relay/b", "main", "Two", "")
    assert github.clock.slept == [pytest.approx(0.6)]
    github.clock.advance(5)
    pulls.open(REPOSITORY, "relay/c", "main", "Three", "")
    assert len(github.clock.slept) == 1


def test_gets_are_never_delayed_and_do_not_start_the_interval(github: FakeGitHub) -> None:
    pulls = paced(github)
    pulls.open(REPOSITORY, "relay/a", "main", "One", "")
    for _ in range(3):
        pulls.find(REPOSITORY, "relay/a", "main")
    assert github.clock.slept == []
    github.clock.advance(1)
    pulls.open(REPOSITORY, "relay/b", "main", "Two", "")
    assert github.clock.slept == []


@pytest.mark.parametrize("method", ["PATCH", "PUT", "DELETE", "POST"])
def test_every_mutating_method_is_paced(github: FakeGitHub, method: str) -> None:
    clock = github.clock
    api = Api(github.url, TOKEN, clock.sleep, pacer=Pacer(clock.sleep, clock.monotonic))
    for _ in range(2):
        with pytest.raises(PublishError, match="404"):
            api.send(method, f"/repos/{REPOSITORY}/pulls/9")
    assert clock.slept == [MIN_MUTATION_INTERVAL_SECONDS]


def test_a_session_spaces_the_mint_and_the_pull_request(
    github: FakeGitHub, config: AppConfig
) -> None:
    clock = github.clock
    pulls = AppSession(REPOSITORY, config, clock.sleep, wall=clock.wall, monotonic=clock.monotonic)
    pulls.open(REPOSITORY, BRANCH, "main", "One", "")
    pulls.open(REPOSITORY, "relay/b", "main", "Two", "")
    assert clock.slept == [1.0, 1.0]
    assert [seen.method for seen in github.requests] == ["GET", "POST", "POST", "POST"]


def test_one_session_never_has_two_requests_in_flight(github: FakeGitHub) -> None:
    github.delay = 0.05
    pulls = paced(github)
    threads = [
        threading.Thread(target=pulls.find, args=(REPOSITORY, BRANCH, "main")) for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(github.requests) == 4
    assert github.most_in_flight == 1

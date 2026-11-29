import httpx2
import pytest
from fake_github import TOKEN, FakeGitHub, Reply

from relay_publish.conditional import (
    MAX_BODY_BYTES,
    MAX_BYTES,
    MAX_ENTRIES,
    ConditionalCache,
)
from relay_publish.github_app import GitHubApp
from relay_publish.publish import Found, PublishError, PullState
from relay_publish.transport import Api

REPOSITORY = "sean-reid/relay"
BRANCH = "relay/run-abcd1234"


def client(github: FakeGitHub, cache: ConditionalCache | None = None) -> GitHubApp:
    return GitHubApp(TOKEN, github.url, github.clock.sleep, cache=cache)


def sent(github: FakeGitHub) -> list[str | None]:
    """The If-None-Match each request carried, in order."""
    return [seen.headers.get("if-none-match") for seen in github.requests]


def test_a_repeated_find_sends_the_etag_and_a_304_returns_the_same_body(
    github: FakeGitHub,
) -> None:
    url = github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    pulls = client(github)
    first = pulls.find(REPOSITORY, BRANCH, "main")
    second = pulls.find(REPOSITORY, BRANCH, "main")
    assert first == second == (Found(url, PullState.OPEN, "a" * 40),)
    held, echoed = sent(github)
    assert held is None
    assert echoed is not None
    assert (github.full_reads, github.not_modified) == (1, 1)


def test_a_repeated_pull_read_is_answered_with_a_304(github: FakeGitHub) -> None:
    github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    pulls = client(github)
    first = pulls.pull(REPOSITORY, 1)
    again = pulls.pull(REPOSITORY, 1)
    assert (
        first
        == again
        == Found("https://github.test/sean-reid/relay/pull/1", PullState.OPEN, "a" * 40)
    )
    assert (github.full_reads, github.not_modified) == (1, 1)


def test_a_changed_pull_is_a_full_response_and_is_then_remembered(github: FakeGitHub) -> None:
    github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    pulls = client(github)
    assert pulls.pull(REPOSITORY, 1).state is PullState.OPEN
    github.pulls[0]["state"] = "closed"
    assert pulls.pull(REPOSITORY, 1).state is PullState.CLOSED
    assert pulls.pull(REPOSITORY, 1).state is PullState.CLOSED
    assert (github.full_reads, github.not_modified) == (2, 1)


def test_every_page_of_a_listing_is_remembered_with_its_next_link(github: FakeGitHub) -> None:
    github.page_size = 2
    urls = [github.plant(REPOSITORY, BRANCH, "main", "open", f"{n:040d}") for n in range(5)]
    pulls = client(github)
    first = pulls.find(REPOSITORY, BRANCH, "main")
    second = pulls.find(REPOSITORY, BRANCH, "main")
    assert [pull.url for pull in second] == urls
    assert first == second
    assert (github.full_reads, github.not_modified) == (3, 3)


def test_a_response_without_an_etag_is_never_remembered(github: FakeGitHub) -> None:
    github.etags = False
    pulls = client(github)
    pulls.find(REPOSITORY, BRANCH, "main")
    pulls.find(REPOSITORY, BRANCH, "main")
    assert sent(github) == [None, None]


def test_an_error_is_never_remembered(github: FakeGitHub) -> None:
    github.script(Reply(500, "boom", {"ETag": '"from-an-error"'}))
    pulls = client(github)
    with pytest.raises(PublishError, match="500"):
        pulls.find(REPOSITORY, BRANCH, "main")
    pulls.find(REPOSITORY, BRANCH, "main")
    assert sent(github) == [None, None]


def test_the_key_is_the_whole_url_with_its_query(github: FakeGitHub) -> None:
    pulls = client(github)
    pulls.find(REPOSITORY, BRANCH, "main")
    pulls.find(REPOSITORY, BRANCH, "dev")
    pulls.find(REPOSITORY, "relay/other", "main")
    assert sent(github) == [None, None, None]
    pulls.find(REPOSITORY, BRANCH, "dev")
    assert sent(github)[-1] is not None


def test_opening_a_pull_request_invalidates_the_remembered_reads(github: FakeGitHub) -> None:
    pulls = client(github)
    pulls.find(REPOSITORY, BRANCH, "main")
    pulls.find(REPOSITORY, BRANCH, "main")
    pulls.open(REPOSITORY, BRANCH, "main", "A title", "")
    found = pulls.find(REPOSITORY, BRANCH, "main")
    assert [seen.method for seen in github.requests] == ["GET", "GET", "POST", "GET"]
    assert sent(github) == [None, sent(github)[1], None, None]
    assert len(found) == 1


def test_patching_a_pull_request_invalidates_only_that_repositorys_reads(
    github: FakeGitHub,
) -> None:
    github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    github.plant("sean-reid/other", BRANCH, "main", "open", "b" * 40)
    api = Api(github.url, TOKEN, github.clock.sleep)
    for repository in (REPOSITORY, "sean-reid/other"):
        api.send("GET", f"/repos/{repository}/pulls/{1 if repository == REPOSITORY else 2}")
    api.send("PATCH", f"/repos/{REPOSITORY}/pulls/1", {"state": "closed"})
    mine = api.send("GET", f"/repos/{REPOSITORY}/pulls/1")
    api.send("GET", "/repos/sean-reid/other/pulls/2")
    assert mine.json()["state"] == "closed"
    assert sent(github)[-2] is None
    assert sent(github)[-1] is not None


def test_the_cache_drops_its_oldest_entry_past_the_limit(github: FakeGitHub) -> None:
    cache = ConditionalCache(limit=3)
    pulls = client(github, cache)
    for base in ("a", "b", "c", "d", "e"):
        pulls.find(REPOSITORY, BRANCH, base)
    assert len(cache) == 3
    pulls.find(REPOSITORY, BRANCH, "a")
    pulls.find(REPOSITORY, BRANCH, "e")
    assert sent(github)[-2] is None
    assert sent(github)[-1] is not None


def test_the_default_limit_holds_a_few_hundred_entries(github: FakeGitHub) -> None:
    assert 200 <= MAX_ENTRIES <= 1000


def remembered(cache: ConditionalCache, url: str, size: int) -> None:
    reply = httpx2.Response(200, headers={"ETag": f'"{url}"'}, content=b"x" * size)
    cache.remember(url, reply)


def test_the_cache_is_bounded_by_bytes_as_well_as_entries() -> None:
    cache = ConditionalCache(limit=100, max_bytes=100, max_body=60)
    for url in ("a", "b", "c"):
        remembered(cache, url, 40)
    assert len(cache) == 2
    assert (cache.etag("a"), cache.etag("b"), cache.etag("c")) == (None, '"b"', '"c"')


def test_a_body_over_the_per_body_limit_is_not_kept_and_forgets_the_old_one() -> None:
    cache = ConditionalCache(limit=100, max_bytes=1000, max_body=60)
    remembered(cache, "a", 10)
    remembered(cache, "a", 61)
    assert cache.etag("a") is None
    assert len(cache) == 0


def test_replacing_an_entry_does_not_count_its_old_body_twice() -> None:
    cache = ConditionalCache(limit=100, max_bytes=100, max_body=100)
    for _ in range(5):
        remembered(cache, "a", 90)
    remembered(cache, "b", 10)
    assert len(cache) == 2


def test_the_default_byte_limits_are_eight_and_one_megabyte() -> None:
    assert (MAX_BYTES, MAX_BODY_BYTES) == (8 * 1024 * 1024, 1024 * 1024)


def test_a_bare_304_for_an_entry_the_cache_no_longer_holds_is_read_again(
    github: FakeGitHub,
) -> None:
    github.plant(REPOSITORY, BRANCH, "main", "open", "a" * 40)
    github.script(Reply(304))
    found = client(github).find(REPOSITORY, BRANCH, "main")
    assert [pull.state for pull in found] == [PullState.OPEN]
    assert sent(github) == [None, None]
    assert len(github.requests) == 2


@pytest.mark.parametrize(
    "spell",
    [
        lambda url: url.replace("http://127.0.0.1", "HTTP://LOCALHOST"),
        lambda url: url.replace("http://127.0.0.1", "http://LocalHost") + "/",
        lambda url: url.replace("http://", "HTTP://"),
    ],
)
def test_a_base_spelled_another_way_still_invalidates_on_a_write(
    github: FakeGitHub, spell: object
) -> None:
    pulls = GitHubApp(TOKEN, spell(github.url), github.clock.sleep)  # type: ignore[operator]
    pulls.find(REPOSITORY, BRANCH, "main")
    pulls.find(REPOSITORY, BRANCH, "main")
    assert github.not_modified == 1
    pulls.open(REPOSITORY, BRANCH, "main", "A title", "")
    assert len(pulls.find(REPOSITORY, BRANCH, "main")) == 1
    assert sent(github)[-1] is None

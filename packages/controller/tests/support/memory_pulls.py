import subprocess
from dataclasses import dataclass
from pathlib import Path

from fake_github import MAX_BODY

from relay_publish.publish import Found, PublishError, PullState, ranked


@dataclass(frozen=True)
class Opened:
    repository: str
    head: str
    base: str
    title: str
    body: str
    url: str


@dataclass
class _Pull:
    repository: str
    branch: str
    base: str
    found: Found


class MemoryPulls:
    """Pull requests held in memory. A pull request opened here takes the commit the bare
    repository at `remote` holds for its branch, as GitHub does."""

    def __init__(self, remote: Path) -> None:
        self.remote = remote
        self.opened: list[Opened] = []
        self.states: dict[str, PullState] = {}
        self.fail_open = False
        self._all: list[_Pull] = []

    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
        return ranked(
            Found(pull.found.url, self.states[pull.found.url], pull.found.head)
            for pull in self._all
            if (pull.repository, pull.branch, pull.base) == (repository, head, base)
        )

    def plant(self, repository: str, branch: str, base: str, state: PullState, commit: str) -> str:
        """A pull request made elsewhere, at any state and commit."""
        url = f"https://github.test/{repository}/pull/{len(self._all) + 1}"
        self._all.append(_Pull(repository, branch, base, Found(url, state, commit)))
        self.states[url] = state
        return url

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        if self.fail_open:
            raise ConnectionError("the pull request call was interrupted")
        if len(body) > MAX_BODY:
            raise PublishError(
                f"gh pr create failed: GraphQL: Body is too long (maximum is {MAX_BODY} "
                "characters) (createPullRequest)"
            )
        done = subprocess.run(
            ["git", "-C", str(self.remote), "rev-parse", "--verify", f"refs/heads/{head}"],
            capture_output=True,
            text=True,
            check=True,
        )
        url = self.plant(repository, head, base, PullState.OPEN, done.stdout.strip())
        self.opened.append(Opened(repository, head, base, title, body, url))
        return url

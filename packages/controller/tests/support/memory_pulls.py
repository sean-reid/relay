from dataclasses import dataclass


@dataclass(frozen=True)
class Opened:
    repository: str
    head: str
    base: str
    title: str
    body: str
    url: str


class MemoryPulls:
    """Pull requests held in memory, with a switch to fail the next open."""

    def __init__(self) -> None:
        self.opened: list[Opened] = []
        self.fail_open = False

    def find(self, repository: str, head: str, base: str) -> str | None:
        for pull in self.opened:
            if (pull.repository, pull.head, pull.base) == (repository, head, base):
                return pull.url
        return None

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        if self.fail_open:
            raise ConnectionError("the pull request call was interrupted")
        url = f"https://github.test/{repository}/pull/{len(self.opened) + 1}"
        self.opened.append(Opened(repository, head, base, title, body, url))
        return url

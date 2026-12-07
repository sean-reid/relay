"""An HTTP client that does what the owner's browser does with relay's page and GitHub's."""

import html
import re
import threading
from typing import Any
from urllib.parse import urljoin

import httpx2


class Browser:
    """`open(url)` is the opener the command calls: it starts a thread that follows the page."""

    def __init__(self, github_url: str, *, follow: bool = True, installs: Any = None) -> None:
        self.github_url = github_url
        self.follow = follow
        self.installs = installs
        self.opened: list[str] = []
        self.locations: list[str] = []
        self.final: httpx2.Response | None = None
        self.page: httpx2.Response | None = None
        self.errors: list[BaseException] = []
        self.threads: list[threading.Thread] = []

    def open(self, url: str) -> bool:
        self.opened.append(url)
        if "/installations/new" in url:
            if self.installs:
                self.installs()
            return True
        if self.follow:
            self.start(url)
        return True

    def start(self, url: str) -> None:
        thread = threading.Thread(target=self._run, args=(url,), daemon=True, name="browser")
        self.threads.append(thread)
        thread.start()

    def _run(self, url: str) -> None:
        try:
            self.visit(url)
        except BaseException as error:
            self.errors.append(error)

    def visit(self, url: str) -> None:
        with httpx2.Client(follow_redirects=False, timeout=30) as client:
            self.page = client.get(url)
            text = self.page.text
            action = html.unescape(re.search(r"action='([^']*)'", text).group(1))  # type: ignore[union-attr]
            manifest = html.unescape(re.search(r"name=manifest value='([^']*)'", text).group(1))  # type: ignore[union-attr]
            answer = client.post(action, data={"manifest": manifest})
            if answer.status_code == 200:
                again = html.unescape(re.search(r"action='([^']*)'", answer.text).group(1))  # type: ignore[union-attr]
                answer = client.post(again)
            location = answer.headers["Location"]
            self.locations.append(location)
            self.final = client.get(location)
            if self.final.status_code == 303:
                self.final = client.get(urljoin(location, self.final.headers["Location"]))

    def join(self) -> None:
        for thread in self.threads:
            thread.join(30)
        assert not self.errors, self.errors

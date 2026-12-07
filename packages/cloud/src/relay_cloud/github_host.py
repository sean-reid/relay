"""Where GitHub is. The real hosts are the default; a test builds the other kind, which is
refused unless it is a loopback address, and nothing in the environment or a flag reaches it."""

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

from relay_cloud.errors import CloudError

REAL_WEB = "https://github.com"
REAL_API = "https://api.github.com"


def _loopback(url: str) -> bool:
    try:
        host = urlsplit(url).hostname
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class GitHubHost:
    web: str = REAL_WEB
    api: str = REAL_API

    def __post_init__(self) -> None:
        if (self.web, self.api) == (REAL_WEB, REAL_API):
            return
        for url in (self.web, self.api):
            if urlsplit(url).scheme != "http" or not _loopback(url):
                raise CloudError(f"A GitHub stand-in must be http://127.0.0.1:PORT, not {url}.")

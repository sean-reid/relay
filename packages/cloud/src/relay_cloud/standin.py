"""The one opening that lets the command talk to something other than AWS, for tests.

Nothing in the command line, the environment or a file builds one. A test imports this class and
passes an instance to `steps.up`, and the constructor refuses anything but a loopback address.
"""

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

from relay_cloud.errors import CloudError


class StoppedForTestError(BaseException):
    """Raised after a named step, to leave the install as a crash there would."""


@dataclass(frozen=True)
class StandIn:
    endpoint: str
    stop_after: str | None = None
    allow_dirty_checkout: bool = False
    reuse_build: bool = False
    github: str | None = None
    app_github: str | None = None
    health_url: str | None = None
    api_url: str | None = None
    beat_wait_seconds: float | None = None
    beat_poll_seconds: float | None = None
    certificate_wait_seconds: float | None = None
    certificate_poll_seconds: float | None = None
    drain_wait_seconds: float | None = None
    drain_poll_seconds: float | None = None

    def __post_init__(self) -> None:
        for name, address in (
            ("GitHub", self.github),
            ("GitHub", self.app_github),
            ("API", self.api_url),
        ):
            if address is not None and urlsplit(address).hostname != "127.0.0.1":
                raise CloudError(
                    f"A stand-in's {name} must be http://127.0.0.1:PORT, not {address}."
                )
        parts = urlsplit(self.endpoint)
        try:
            loopback = (
                parts.hostname is not None and ipaddress.ip_address(parts.hostname).is_loopback
            )
        except ValueError:
            loopback = False
        if parts.scheme != "http" or not loopback or parts.port is None:
            raise CloudError(f"A stand-in must be http://127.0.0.1:PORT, not {self.endpoint}.")

    def reached(self, step: str) -> None:
        if self.stop_after == step:
            raise StoppedForTestError(step)

    def tofu_env(self) -> dict[str, str]:
        """The endpoint for every service, and a proxy to the same server: S3 Control puts the
        account id in front of the host name, which only a proxy can resolve."""
        return {
            "AWS_ENDPOINT_URL": self.endpoint,
            "HTTP_PROXY": self.endpoint,
            "http_proxy": self.endpoint,
        }

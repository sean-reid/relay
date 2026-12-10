class Terminated(BaseException):
    """The terminal closed or the process was asked to stop; the run ends as soon as it is safe."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class CloudError(Exception):
    """A failure the owner can act on: the message says what happened and what to do next."""


class AliasInUseError(CloudError):
    """CloudFront refused a host name because a DNS record for it points at another distribution."""

"""The steps that end a carry early."""

from relay_controller.session import Session


class Stopping(Session):
    def _paused(self) -> bool:
        """Whether the caller wants this carry to end before the next attempt starts."""
        return self.pace is not None and self.pace(self.record)

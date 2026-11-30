from typing import Any

from botocore.exceptions import ConnectionClosedError


class LosesTheReply:
    """A client whose first transaction lands and then reports a dropped connection."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.lost = False

    def transact_write_items(self, **request: Any) -> Any:
        done = self.client.transact_write_items(**request)
        if not self.lost:
            self.lost = True
            raise ConnectionClosedError(endpoint_url="http://localhost:8000")
        return done

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError, ConnectionClosedError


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


class NeverReplies(LosesTheReply):
    def transact_write_items(self, **request: Any) -> Any:
        raise ConnectionClosedError(endpoint_url="http://localhost:8000")


class DropsTheRequest(LosesTheReply):
    """A client whose first transaction never reaches the table and reports a dropped connection."""

    def transact_write_items(self, **request: Any) -> Any:
        if not self.lost:
            self.lost = True
            raise ConnectionClosedError(endpoint_url="http://localhost:8000")
        return self.client.transact_write_items(**request)


class LandsThenCancels(LosesTheReply):
    """A client whose first transaction lands after `before` runs, then reports a retryable cancel."""

    def __init__(self, client: Any, before: Callable[[], object] | None = None) -> None:
        super().__init__(client)
        self.before = before

    def transact_write_items(self, **request: Any) -> Any:
        if self.lost:
            return self.client.transact_write_items(**request)
        self.lost = True
        if self.before is not None:
            self.before()
        else:
            self.client.transact_write_items(**request)
        reasons: Any = [{"Code": "TransactionConflict"}] * len(request["TransactItems"])
        raise ClientError(
            {
                "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
                "CancellationReasons": reasons,
            },
            "TransactWriteItems",
        )

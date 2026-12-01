"""Records what boto3 clients send to DynamoDB and S3, as the IAM action and the key it would be
checked against: for a table the partition key value, for S3 the bucket's role and the key."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

TRANSACT_ACTIONS = {
    "Put": "PutItem",
    "Update": "UpdateItem",
    "Delete": "DeleteItem",
    "ConditionCheck": "ConditionCheckItem",
}
S3_ACTIONS = {
    "GetObject": "GetObject",
    "HeadObject": "GetObject",
    "PutObject": "PutObject",
    "DeleteObject": "DeleteObject",
    "DeleteObjects": "DeleteObject",
    "ListObjectsV2": "ListBucket",
    "ListObjects": "ListBucket",
}


@dataclass(frozen=True)
class Touch:
    """One IAM check: the action, what it was on, and the keys the condition sees.

    `resource` is `table`, `index`, or the bucket's role. `keys` holds the partition key values
    DynamoDB puts in `dynamodb:LeadingKeys` for this check, or the S3 key or listed prefix."""

    action: str
    resource: str
    keys: tuple[str, ...]
    call: str
    path: str = ""


@dataclass
class Recorder:
    buckets: Mapping[str, str]
    touches: list[Touch] = field(default_factory=list)
    refused: list[tuple[str, int]] = field(default_factory=list)
    active: bool = False
    after_listing: Callable[[str, dict[str, Any]], None] | None = None

    def attach(self, client: Any) -> Any:
        client.meta.events.register("before-parameter-build.dynamodb.*", self._dynamodb)
        client.meta.events.register("before-parameter-build.s3.*", self._s3)
        client.meta.events.register("after-call.s3.*", self._answered)
        return client

    def _answered(
        self,
        http_response: Any,
        parsed: dict[str, Any],
        model: Any,
        context: dict[str, Any],
        **_: Any,
    ) -> None:
        if model.name == "ListObjectsV2" and self.after_listing is not None:
            self.after_listing(context.get("key", ""), parsed)
        if self.active and http_response.status_code in {403, 404}:
            self.refused.append(
                (f"{model.name} {context.get('key', '')}", http_response.status_code)
            )

    def _add(self, touch: Touch) -> None:
        if self.active:
            self.touches.append(touch)

    def _dynamodb(self, params: dict[str, Any], model: Any, **_: Any) -> None:
        operation = model.name
        index = params.get("IndexName") is not None
        resource = "index" if index else "table"
        if operation in {"GetItem", "PutItem", "UpdateItem", "DeleteItem"}:
            item = params.get("Key") or params["Item"]
            self._add(
                Touch(
                    f"dynamodb:{operation}",
                    resource,
                    (item["pk"]["S"],),
                    operation,
                    item["sk"]["S"],
                )
            )
        elif operation == "BatchGetItem":
            found = [
                key["pk"]["S"]
                for request in params["RequestItems"].values()
                for key in request["Keys"]
            ]
            self._add(
                Touch("dynamodb:BatchGetItem", resource, tuple(dict.fromkeys(found)), operation)
            )
        elif operation == "Query":
            self._add(
                Touch(
                    "dynamodb:Query",
                    resource,
                    (_query_key(params),),
                    operation,
                    _query_path(params),
                )
            )
        elif operation == "TransactWriteItems":
            for write in params["TransactItems"]:
                ((kind, body),) = write.items()
                item = body.get("Key") or body["Item"]
                self._add(
                    Touch(
                        f"dynamodb:{TRANSACT_ACTIONS[kind]}",
                        "table",
                        (item["pk"]["S"],),
                        operation,
                        item["sk"]["S"],
                    )
                )
        else:
            self._add(Touch(f"dynamodb:{operation}", "table", (), operation))

    def _s3(self, params: dict[str, Any], model: Any, context: dict[str, Any], **_: Any) -> None:
        operation = model.name
        context["key"] = params.get("Key") or params.get("Prefix", "")
        action = f"s3:{S3_ACTIONS.get(operation, operation)}"
        role = self.buckets.get(params.get("Bucket", ""), "unknown")
        if action == "s3:ListBucket":
            self._add(Touch(action, role, (), operation, params.get("Prefix", "")))
        elif operation == "DeleteObjects":
            for item in params["Delete"]["Objects"]:
                self._add(Touch(action, role, (), operation, item["Key"]))
        else:
            self._add(Touch(action, role, (), operation, params["Key"]))


def _query_key(params: Mapping[str, Any]) -> str:
    """The value the first equality in the key condition compares the partition key with."""
    expression = params["KeyConditionExpression"]
    name, value = expression.split("=", 1)[0].strip(), expression.split("=", 1)[1].split()[0]
    assert params["ExpressionAttributeNames"][name] in {"pk", "gsi1pk"}, expression
    return str(params["ExpressionAttributeValues"][value]["S"])


def _query_path(params: Mapping[str, Any]) -> str:
    return str(params.get("IndexName") or "")

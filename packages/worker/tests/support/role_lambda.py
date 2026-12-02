"""What the publish path does to Lambda: the real `lambda_invoker` calling through a recording client."""

import io
from typing import Any
from unittest import mock

from iam_text import Check

from relay_publish.brokered import lambda_invoker

FUNCTION = "relay-github-token"


def invoked_checks() -> list[Check]:
    """The IAM checks of one token request, from the arguments the client was called with.

    A call with a Qualifier is authorised on the alias; one without is on the function."""
    asked: list[dict[str, Any]] = []

    class Client:
        def invoke(self, **call: Any) -> dict[str, Any]:
            asked.append(call)
            return {"Payload": io.BytesIO(b'{"refused": "no_run"}')}

    client = Client()
    with mock.patch("relay_publish.brokered._client", return_value=client):
        lambda_invoker(FUNCTION)("abcd1234-0001")
    return [_check(call) for call in asked]


def _check(call: dict[str, Any]) -> Check:
    name = "live" if call.get("Qualifier") == "live" else "function"
    return Check("lambda:InvokeFunction", "lambda", name, name, (), "")

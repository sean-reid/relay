"""Installation tokens handed out by the token function, so no key is held on this machine."""

import functools
import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from relay_domain.commandline import FROM_CLONE, relay_command
from relay_domain.publishing import HAND_OFF_AGAIN, WAITS_FOR_OWNER
from relay_publish.publish import PublishError, RefusedError
from relay_publish.tokens import REFRESH_MARGIN_SECONDS, _expiry
from relay_store.clients import lambda_client

Invoke = Callable[[str], Mapping[str, Any]]
ALIAS = "live"
MAX_REASON = 40


@dataclass(frozen=True)
class _Held:
    token: str = field(repr=False)
    expires_at: float


@functools.cache
def _client() -> Any:
    return lambda_client()


def lambda_invoker(function: str) -> Invoke:
    """An `invoke` that calls the function's live alias once, with no retry, and parses its reply."""
    client = _client()

    def invoke(run_id: str) -> Mapping[str, Any]:
        try:
            response = client.invoke(
                FunctionName=function,
                Qualifier=ALIAS,
                InvocationType="RequestResponse",
                Payload=json.dumps({"run_id": run_id}).encode(),
            )
            body = response["Payload"].read()
        except Exception as error:
            raise PublishError(
                f"the token function could not be invoked ({type(error).__name__})"
            ) from None
        if response.get("FunctionError"):
            raise PublishError("the token function failed")
        try:
            reply = json.loads(body)
        except ValueError:
            raise PublishError("the token function's reply was not JSON") from None
        if not isinstance(reply, dict):
            raise PublishError("the token function's reply was not what was expected")
        return reply

    return invoke


COMMAND = relay_command("cloud up")
NO_APP = (
    f"No GitHub App is set up, so this run can't be published. Run `{COMMAND}` to set one up, "
    "or store its id and key in /relay/secrets/github-app-id and /relay/secrets/github-app-key. "
    f"{FROM_CLONE} {WAITS_FOR_OWNER}"
)
# The whole sentence has 300 characters, 140 of them the longest repository's name.
NOT_LISTED = (
    "Publishing to {repository} is not allowed. Install the App, run "
    f"`{COMMAND} --github-allow NAME` (own stack: cloud finish; clone: uv run). {WAITS_FOR_OWNER}"
)
# Both facts this refusal compares are kept as written, so no later try differs.
OTHER_REPOSITORY = (
    f"This run can't be published: its stored handoff names another repository. {HAND_OFF_AGAIN}"
)


def _reason(raw: object) -> str:
    text = str(raw)
    return text if text.replace("_", "").isalnum() and len(text) <= MAX_REASON else "unknown"


class BrokeredTokens:
    """The token the function issues for one run, kept until shortly before it expires.

    Nothing is written to disk and no token appears in the repr.
    """

    def __init__(
        self,
        run_id: str,
        repository: str,
        invoke: Invoke,
        *,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._run_id = run_id
        self._repository = repository
        self._invoke = invoke
        self._wall = wall
        self._lock = threading.RLock()
        self._held: _Held | None = None

    def __repr__(self) -> str:
        return f"BrokeredTokens({self._run_id!r}, {self._repository!r})"

    def current(self) -> str:
        with self._lock:
            held = self._held
            if held is not None and self._wall() < held.expires_at - REFRESH_MARGIN_SECONDS:
                return held.token
            self._held = None
            self._held = held = self._fetch()
            return held.token

    def reject(self, token: str) -> bool:
        with self._lock:
            if self._held is None or self._held.token != token:
                return False
            self._held = None
            return True

    def _fetch(self) -> _Held:
        reply = self._invoke(self._run_id)
        if "refused" in reply:
            reason = _reason(reply["refused"])
            if reason == "no_app":
                raise RefusedError(NO_APP)
            if reason == "repository_not_listed":
                raise RefusedError(NOT_LISTED.format(repository=self._repository))
            if reason == "manifest_repository":
                raise RefusedError(OTHER_REPOSITORY)
            raise PublishError(f"the token function refused a token ({reason})")
        token, repository = reply.get("token"), reply.get("repository")
        expires_at = _expiry(reply.get("expires_at"))
        if not isinstance(token, str) or not token or not expires_at:
            raise PublishError("the token function's reply was not what was expected")
        if repository != self._repository:
            raise PublishError("the token function answered for a different repository")
        return _Held(token, expires_at)

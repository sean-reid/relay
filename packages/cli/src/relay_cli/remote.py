"""The control API as the CLI uses it: bounded, polite, and unable to leak a signed URL."""

import json
import re
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit

from relay_auth import strictjson
from relay_auth.netio import Reply, TooLargeError, send
from relay_domain.advice import PassChanceReply
from relay_domain.carry import EarlierRun
from relay_domain.estimate import SpentHistory
from relay_domain.identifiers import RUN_ID_PATTERN
from relay_domain.manifest import RunManifest
from relay_domain.opening import OpenedAttempt
from relay_store.records import LIST_LIMIT_MAX, choose

MAX_BODY_BYTES = 16 << 20
TIMEOUT_SECONDS = 35
DEADLINE_SECONDS = 120
TRIES = 4
MAX_WAIT_SECONDS = 30.0
DEFAULT_WAIT_SECONDS = 2.0
_RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_REFERENCE = re.compile(RUN_ID_PATTERN)


class RemoteError(Exception):
    """The API refused a request, or could not be reached (status 0)."""

    def __init__(
        self, status: int, code: str, message: str, problems: list[str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.problems = problems or []


def wait_seconds(reply: Reply) -> float:
    """How long a 429 or 503 asks for, within bounds."""
    try:
        asked = float(reply.headers.get("retry-after", DEFAULT_WAIT_SECONDS))
    except ValueError:
        asked = DEFAULT_WAIT_SECONDS
    return min(max(asked, 0.0), MAX_WAIT_SECONDS)


class ApiClient:
    """JSON calls to the API with a fresh access token each time."""

    def __init__(
        self,
        base_url: str,
        token: Callable[[], str],
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._sleep = sleep

    @property
    def host(self) -> str | None:
        return urlsplit(self._base).hostname

    def call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        accept: str = "application/json",
        tries: int = TRIES,
        timeout: float = TIMEOUT_SECONDS,
    ) -> Reply:
        """Send a request, repeating after Retry-After on 429 and 503, and return a 2xx reply.

        `tries` and `timeout` bound a read that must not hold up its caller.
        """
        url = self._base + path + (f"?{urlencode(params, doseq=True)}" if params else "")
        payload = None if body is None else json.dumps(body, separators=(",", ":")).encode()
        for attempt in range(1, tries + 1):
            sent = {
                "Authorization": f"Bearer {self._token()}",
                "Accept": accept,
                **({"Content-Type": "application/json"} if payload is not None else {}),
                **(headers or {}),
            }
            try:
                reply = send(
                    method,
                    url,
                    content=payload,
                    headers=sent,
                    limit=MAX_BODY_BYTES,
                    deadline=min(DEADLINE_SECONDS, timeout * tries),
                    timeout=timeout,
                )
            except TooLargeError as error:
                raise RemoteError(0, "too_large", str(error)) from None
            except ConnectionError as error:
                raise RemoteError(0, "unreachable", f"could not reach the API: {error}") from None
            if reply.status in (429, 503) and attempt < tries:
                self._sleep(wait_seconds(reply))
                continue
            if 200 <= reply.status < 300:
                return reply
            raise refusal(reply)
        raise AssertionError("unreachable")

    def json(self, method: str, path: str, **options: Any) -> Any:
        return load(self.call(method, path, **options))


def load(reply: Reply) -> Any:
    try:
        return strictjson.loads(reply.body)
    except (ValueError, RecursionError):
        raise RemoteError(
            reply.status, "bad_reply", "the API answered with something other than JSON"
        ) from None


def refusal(reply: Reply) -> RemoteError:
    """The error the API's envelope carries, or a plain one when the reply is not an envelope."""
    try:
        error = load(reply)["error"]
        return RemoteError(
            reply.status,
            str(error["code"]),
            str(error["message"]),
            [str(item) for item in error.get("problems") or []],
        )
    except (RemoteError, KeyError, TypeError, AttributeError):
        return RemoteError(reply.status, "error", f"the API answered HTTP {reply.status}")


def runs(
    client: ApiClient, limit: int, before: str | None, states: tuple[str, ...]
) -> tuple[list[dict[str, Any]], str | None, list[str]]:
    """The page's runs, the cursor after it, and the runs whose record cannot be read, which an
    API that does not name them reports as none."""
    params: dict[str, Any] = {"limit": limit}
    if before:
        params["before"] = before
    if states:
        params["state"] = list(states)
    page = client.json("GET", "/runs", params=params)
    items = list(page["items"])
    if any(not isinstance(item, dict) or not isinstance(item.get("run"), dict) for item in items):
        raise RemoteError(
            200,
            "bad_reply",
            "the API lists runs in an older shape than this CLI reads; update the API",
        )
    items = [{"run": item["run"], "summary": item.get("summary")} for item in items]
    return items, page["next"], [str(run_id) for run_id in page.get("damaged") or []]


def every_run_id(client: ApiClient) -> Iterator[str]:
    before = None
    while True:
        items, before, damaged = runs(client, LIST_LIMIT_MAX, before, ())
        yield from (item["run"]["run_id"] for item in items)
        yield from damaged
        if before is None:
            return


def resolve(client: ApiClient, reference: str) -> str:
    """The run id `reference` names. A full id is taken as it is; a prefix is looked up in the list."""
    if _RUN_ID.fullmatch(reference):
        return reference
    if not _REFERENCE.fullmatch(reference):
        return choose(reference, ())
    return choose(reference, every_run_id(client))


def report(client: ApiClient, reference: str) -> dict[str, Any]:
    data = client.json("GET", f"/runs/{resolve(client, reference)}/report")
    if not isinstance(data, dict):
        raise RemoteError(200, "bad_reply", "the API answered with something other than a report")
    return data


def detail(client: ApiClient, reference: str) -> dict[str, Any]:
    data = client.json("GET", f"/runs/{resolve(client, reference)}")
    if not isinstance(data, dict):
        raise RemoteError(200, "bad_reply", "the API answered with something other than a run")
    return data


def spend_history(client: ApiClient, runs: int, repository: str | None = None) -> SpentHistory:
    """The API's rows of what finished tasks of the newest `runs` runs cost, and, with
    `repository`, whether a submit for it goes to the classification service."""
    params = {"runs": runs, **({} if repository is None else {"repository": repository})}
    try:
        return SpentHistory.model_validate(client.json("GET", "/history/spend", params=params))
    except ValueError:
        raise RemoteError(
            200, "bad_reply", "the API answered with something other than a spend history"
        ) from None


def carry_basis(client: ApiClient, run_id: str) -> EarlierRun:
    """What the API holds of an earlier run that deciding a carry reads."""
    try:
        return EarlierRun.model_validate(client.json("GET", f"/runs/{run_id}/carry-basis"))
    except ValueError:
        raise RemoteError(
            200, "bad_reply", "the API answered with something other than an earlier run"
        ) from None


def pass_chances(client: ApiClient, manifest: RunManifest, brief: str) -> PassChanceReply:
    """What the API's routing service says each task of the handoff is likely to do."""
    try:
        return PassChanceReply.model_validate(
            client.json(
                "POST",
                "/advice/estimate",
                body={"manifest": manifest.model_dump(mode="json"), "brief": brief},
                tries=1,
            )
        )
    except ValueError:
        raise RemoteError(
            200, "bad_reply", "the API answered with something other than pass chances"
        ) from None


def opened_attempt(client: ApiClient, run_id: str, task: str, number: int | None) -> OpenedAttempt:
    """An attempt of a task, its checks, and the bundle that holds its commit, as the API reads them."""
    found = "last" if number is None else str(number)
    try:
        return OpenedAttempt.model_validate(
            client.json("GET", f"/runs/{run_id}/tasks/{task}/attempts/{found}")
        )
    except ValueError:
        raise RemoteError(
            200, "bad_reply", "the API answered with something other than an attempt"
        ) from None


def attempt_log(
    client: ApiClient, run_id: str, task: str, number: int, check_id: str
) -> bytes | None:
    """The log a check of the attempt wrote, or None when the API keeps none."""
    try:
        return client.call(
            "GET",
            f"/runs/{run_id}/tasks/{task}/attempts/{number}/checks/{check_id}/log",
            accept="application/octet-stream",
        ).body
    except RemoteError as error:
        if error.status == 404 and error.code == "no_log":
            return None
        raise


def attempt_bundle(client: ApiClient, run_id: str, task: str, number: int) -> bytes | None:
    """The bytes of the attempt's bundle, or None when the API says none is kept."""
    try:
        return client.call(
            "GET",
            f"/runs/{run_id}/tasks/{task}/attempts/{number}/bundle",
            accept="application/octet-stream",
        ).body
    except RemoteError as error:
        if error.status == 404 and error.code == "no_bundle":
            return None
        raise

"""Routing advice in shadow mode: ask a classification service which tier each task of a new run
needs, and keep the answer with the run. Nothing here changes how the run is routed.

The client and its SDK are imported when an ask is made, so a failure to import them is a stored
reason and never stops the API starting. Every failure becomes a stored reason; `advise` raises
nothing the caller must handle.
"""

import contextvars
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import boto3
from botocore.config import Config

from relay_domain.advice import AdviceRecord, AdviceUsage, NoAdvice
from relay_domain.manifest import RunManifest
from relay_routing.wording import WORDING_VERSION

KEY_PARAMETER = "RELAY_ROUTING_KEY_PARAMETER"
REPOSITORIES = "RELAY_ROUTING_REPOSITORIES"
ASK_SECONDS = 4.0
WRITE_SECONDS = 2.0
MIN_REMAINING_SECONDS = ASK_SECONDS + WRITE_SECONDS
CREDENTIAL_STATUSES = (401, 403)
LOG = logging.getLogger("relay_api")
_SSM = Config(connect_timeout=1, read_timeout=1.5, retries={"total_max_attempts": 1})
_QUIET = ("botocore", "botocore.parsers", "botocore.endpoint", "botocore.client", "boto3")

type Load = Callable[[], tuple[RunManifest, bytes]]


class BriefError(Exception):
    """The bundle's brief could not be read, or the manifest names another file for it."""


class _Held:
    """Holds the key so a traceback's frame locals show this object, not the key."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __repr__(self) -> str:
        return "_Held()"


def ssm_client() -> Any:
    return boto3.session.Session().client("ssm", config=_SSM)


def _quiet() -> None:
    """The reply to GetParameter holds the key, and botocore logs replies at DEBUG."""
    for name in _QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)


class KeySource:
    """The service's key, read from the parameter named at construction on first use and kept in
    memory until `forget`. A failed read returns None and is tried again later."""

    def __init__(self, parameter: str, client: Any = None) -> None:
        self._parameter = parameter
        self._client = client
        self._held: _Held | None = None
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "KeySource()"

    def get(self) -> str | None:
        with self._lock:
            if self._held is None:
                self._held = self._read()
            return None if self._held is None else self._held.value

    def forget(self) -> None:
        with self._lock:
            self._held = None

    def _read(self) -> _Held | None:
        _quiet()
        try:
            if self._client is None:
                self._client = ssm_client()
            reply = self._client.get_parameter(Name=self._parameter, WithDecryption=True)
            value = reply["Parameter"]["Value"]
        except Exception as error:
            LOG.warning("could not read the routing key: %s", type(error).__name__)
            return None
        return _Held(value) if isinstance(value, str) and value.strip() else None


def _within[T](seconds: float, work: Callable[[], T]) -> T:
    """The result of `work`, run in a thread the caller stops waiting for after `seconds`.

    The thread keeps the caller's context, so a request's store budget holds in it. Whatever the
    thread raises reaches the caller as an Exception.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = work()
        except BaseException as error:
            box["error"] = error

    thread = threading.Thread(target=contextvars.copy_context().run, args=(target,), daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        raise TimeoutError
    error = box.get("error")
    if isinstance(error, Exception):
        raise error
    if error is not None:
        raise RuntimeError(type(error).__name__)
    value: T = box["value"]
    return value


def _never_wait(seconds: float) -> None:
    raise RuntimeError("the advice client never retries")


class Advisor:
    def __init__(
        self,
        repositories: frozenset[str],
        key: KeySource | None,
        *,
        base_url: str | None = None,
        ask_seconds: float = ASK_SECONDS,
    ) -> None:
        self._repositories = repositories
        self._key = key
        self._base_url = base_url
        self._ask_seconds = ask_seconds

    def __repr__(self) -> str:
        return "Advisor()"

    def advise(self, run_id: str, repository: str, load: Load) -> AdviceRecord:
        """The record for a run just queued. Asks only for a repository on the list; reading,
        asking and answering take at most `ask_seconds` in all, with one attempt and no retry."""
        if repository.lower() not in self._repositories:
            return _none(run_id, NoAdvice.NOT_LISTED)
        try:
            return _within(self._ask_seconds, lambda: self._ask(run_id, load))
        except TimeoutError:
            return _none(run_id, NoAdvice.DEADLINE)
        except BriefError:
            return _none(run_id, NoAdvice.BRIEF)
        except Exception as error:
            LOG.warning("routing advice failed for %s: %s", run_id, type(error).__name__)
            return _none(run_id, NoAdvice.FAILED)

    def _ask(self, run_id: str, load: Load) -> AdviceRecord:
        key = None if self._key is None else self._key.get()
        if key is None:
            return _none(run_id, NoAdvice.NO_KEY)
        manifest, brief = load()
        from relay_routing.jev import (
            DEFAULT_BASE_URL,
            JevClient,
            JevRequestError,
            JevUnavailableError,
            JevUnusableError,
        )
        from relay_routing.tier_questions import estimates, prompt_for

        prompt = prompt_for(brief.decode("utf-8", errors="replace"), manifest)
        unasked = {"brief_cut": prompt.brief_cut, "unasked": prompt.unasked}
        if not prompt.questions:
            return _none(run_id, NoAdvice.NO_CODE_TASKS, **unasked)
        seconds = self._ask_seconds
        try:
            client = JevClient(
                key,
                base_url=self._base_url or DEFAULT_BASE_URL,
                timeout_seconds=seconds * 0.4,
                deadline_seconds=seconds * 0.75,
                max_attempts=1,
                max_concurrency=1,
                sleep=_never_wait,
            )
        except ValueError:
            return _none(run_id, NoAdvice.NO_KEY)
        try:
            with client:
                advice = client.ask(prompt.state, prompt.questions)
        except JevRequestError as error:
            if error.status in CREDENTIAL_STATUSES and self._key is not None:
                self._key.forget()
            return _none(run_id, NoAdvice.REFUSED)
        except JevUnusableError:
            return _none(run_id, NoAdvice.UNUSABLE)
        except JevUnavailableError:
            return _none(run_id, NoAdvice.UNAVAILABLE)
        return AdviceRecord(
            schema_version="1.0",
            run_id=run_id,
            asked_at=datetime.now(UTC),
            wording_version=WORDING_VERSION,
            model=advice.model,
            estimates=estimates(advice),
            usage=AdviceUsage(
                input_tokens=advice.input_tokens,
                output_tokens=advice.output_tokens,
                cost_nanos=advice.cost_nanos,
                latency_seconds=advice.latency_seconds,
                attempts=advice.attempts,
            ),
            **unasked,
        )


def _none(run_id: str, reason: NoAdvice, **fields: Any) -> AdviceRecord:
    return AdviceRecord(
        schema_version="1.0",
        run_id=run_id,
        asked_at=datetime.now(UTC),
        wording_version=WORDING_VERSION,
        reason=reason,
        **fields,
    )


def make_advisor(environ: Mapping[str, str], client: Any = None) -> Advisor:
    """The advisor the environment describes: the repositories on RELAY_ROUTING_REPOSITORIES,
    comma separated, and the key at the SSM parameter RELAY_ROUTING_KEY_PARAMETER. Without a
    parameter name every listed run is stored as having no key."""
    listed = frozenset(
        name.strip().lower() for name in environ.get(REPOSITORIES, "").split(",") if name.strip()
    )
    parameter = environ.get(KEY_PARAMETER, "").strip()
    return Advisor(listed, KeySource(parameter, client) if parameter else None)

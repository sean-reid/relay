"""Routing advice in shadow mode: ask a classification service which tier each task of a new run
needs, and keep the answer with the run. Nothing here changes how the run is routed.

The client and its SDK are imported when an advisor is built, and `warm` does that at start, so
a request that finds them loaded never imports. A failure to import or build is stored as the
reason, never stops the API starting, and is tried again on the next ask. `advise` raises
nothing the caller must handle.
"""

import contextlib
import contextvars
import importlib
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from types import ModuleType
from typing import Any, NamedTuple

from botocore.config import Config

from relay_api import aws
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
    return aws.client("ssm", _SSM)


class _Client(NamedTuple):
    jev: ModuleType
    questions: ModuleType


def _load_client() -> _Client:
    return _Client(
        importlib.import_module("relay_routing.jev"),
        importlib.import_module("relay_routing.tier_questions"),
    )


def _prime(client: _Client) -> None:
    """Build and close one client with a placeholder key, which makes the SDK set up its HTTP
    stack and TLS context now instead of in the first ask. Makes no request."""
    with client.jev.JevClient(
        "tsk-placeholder-never-sent", max_attempts=1, max_concurrency=1, sleep=_never_wait
    ):
        pass


def warm(environ: Mapping[str, str]) -> None:
    """Import the advice client and build the SSM client, for an environment that lists
    repositories and names the key parameter. Makes no request and reads no key. Raises nothing:
    what fails here is tried again when the advisor is built and when it is asked."""
    if not environ.get(REPOSITORIES, "").strip() or not environ.get(KEY_PARAMETER, "").strip():
        return
    for build in (lambda: _prime(_load_client()), ssm_client):
        try:
            build()
        except Exception as error:
            LOG.warning("could not prepare routing advice: %s", type(error).__name__)


def _quiet() -> None:
    """The reply to GetParameter holds the key, and botocore logs replies at DEBUG."""
    for name in _QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)


class KeySource:
    """The service's key, read from the parameter named at construction on first use and kept in
    memory until `forget`. A failed read returns None and is tried again later."""

    def __init__(self, parameter: str, client: Any = None, label: str = "routing key") -> None:
        self._label = label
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
            LOG.warning("could not read the %s: %s", self._label, type(error).__name__)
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
        self._client: _Client | None = None
        self._load_lock = threading.Lock()
        if repositories and key is not None:
            with contextlib.suppress(Exception):
                self._client = _load_client()

    def __repr__(self) -> str:
        return "Advisor()"

    def listed(self, repository: str) -> bool:
        return repository.lower() in self._repositories

    def advise(self, run_id: str, repository: str, load: Load) -> AdviceRecord:
        """The record for a run just queued. Asks only for a repository on the list; reading,
        asking and answering take at most `ask_seconds` in all, with one attempt and no retry."""
        if not self.listed(repository):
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

    def _loaded(self) -> _Client:
        """The client, imported again under a lock when the import at start failed."""
        with self._load_lock:
            if self._client is None:
                self._client = _load_client()
            return self._client

    def _ask(self, run_id: str, load: Load) -> AdviceRecord:
        key = None if self._key is None else self._key.get()
        if key is None:
            return _none(run_id, NoAdvice.NO_KEY)
        jev, questions = self._loaded()
        manifest, brief = load()
        prompt = questions.prompt_for(brief.decode("utf-8", errors="replace"), manifest)
        unasked = {"brief_cut": prompt.brief_cut, "unasked": prompt.unasked}
        if not prompt.questions:
            return _none(run_id, NoAdvice.NO_CODE_TASKS, **unasked)
        seconds = self._ask_seconds
        try:
            client = jev.JevClient(
                key,
                base_url=self._base_url or jev.DEFAULT_BASE_URL,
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
        except jev.JevRequestError as error:
            if error.status in CREDENTIAL_STATUSES and self._key is not None:
                self._key.forget()
            return _none(run_id, NoAdvice.REFUSED)
        except jev.JevUnusableError:
            return _none(run_id, NoAdvice.UNUSABLE)
        except jev.JevUnavailableError:
            return _none(run_id, NoAdvice.UNAVAILABLE)
        return AdviceRecord(
            schema_version="1.0",
            run_id=run_id,
            asked_at=datetime.now(UTC),
            wording_version=WORDING_VERSION,
            model=advice.model,
            estimates=questions.estimates(advice),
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

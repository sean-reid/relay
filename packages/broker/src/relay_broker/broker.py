"""One request for a token: read the store, decide, take a slot, mint, and say what happened."""

import logging
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_broker.decide import (
    HOURLY_LIMIT,
    PER_RUN_SECONDS,
    WINDOW_SECONDS,
    Facts,
    Refusal,
    decide,
)
from relay_broker.sources import (
    AppNotSetUpError,
    Key,
    KeySource,
    KeyUnreadableError,
    read_manifest,
)
from relay_domain.identifiers import RUN_ID_PATTERN
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_publish.appconfig import NO_KEY, AppConfig, CredentialsRejectedError
from relay_publish.tokens import InstallationTokens
from relay_publish.transport import ApiError
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_broker import HOURLY, BrokerCounters, Counters, Slot
from relay_store.errors import StoreError, UnknownRunError
from relay_store.repository_list import RepositoriesUnreadableError, RepositoryList

LOG = logging.getLogger("relay_broker")
logging.getLogger().setLevel(logging.WARNING)
LOG.setLevel(logging.INFO)
for _library in ("boto3", "botocore", "urllib3", "httpx2", "httpcore", "httpcore2"):
    logging.getLogger(_library).setLevel(logging.WARNING)
MAX_BRIEF_SLEEP_SECONDS = 2.0
_RUN_ID = re.compile(RUN_ID_PATTERN)


def _brief_sleep(seconds: float) -> None:
    time.sleep(min(seconds, MAX_BRIEF_SLEEP_SECONDS))


class Broker:
    def __init__(
        self,
        records: DynamoRecords,
        s3: Any,
        bucket: str,
        keys: KeySource,
        repositories: RepositoryList,
        api: str,
        clock: Callable[[], float] = time.time,
        hourly_limit: int = HOURLY_LIMIT,
    ) -> None:
        self._records = records
        self._counters = BrokerCounters(records)
        self._s3 = s3
        self._bucket = bucket
        self._keys = keys
        self._repositories = repositories
        self._api = api
        self._clock = clock
        self._hourly_limit = hourly_limit

    def handle(self, event: object) -> dict[str, str]:
        """The reply to one request: a token for one repository, or the reason for a refusal.

        Nothing escapes: a failure of any kind is a refusal with a fixed reason.
        """
        run_id = event.get("run_id") if isinstance(event, Mapping) else None
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            return self._refuse(None, None, Refusal.BAD_REQUEST)
        repository: str | None = None
        try:
            run, request = self._read(run_id)
            repository = None if run is None else run.repository
            return self._answer(run_id, run, request)
        except Exception as error:
            unreadable = isinstance(error, StoreError | ClientError | BotoCoreError)
            reason = Refusal.STORE_UNREADABLE if unreadable else Refusal.INTERNAL_ERROR
            return self._refuse(run_id, repository, reason, error)

    def _read(self, run_id: str) -> tuple[RunRecord | None, PublishRequest | None]:
        try:
            run = self._records.run(run_id)
        except UnknownRunError:
            return None, None
        return run, self._records.publish_request(run_id)

    def _answer(
        self, run_id: str, run: RunRecord | None, request: PublishRequest | None
    ) -> dict[str, str]:
        manifest = (
            None if run is None else read_manifest(self._s3, self._bucket, run.input_revision)
        )
        now = int(self._clock())
        refusal = decide(
            Facts(
                run,
                request,
                manifest,
                self._counters_of(run_id, run),
                self._listed(),
                now,
                self._hourly_limit,
            )
        )
        if refusal is not None:
            return self._refuse(run_id, None if run is None else run.repository, refusal)
        assert run is not None
        taken = self._take(run_id, now)
        if isinstance(taken, Refusal):
            return self._refuse(run_id, run.repository, taken)
        reply = self._issue(run_id, run.repository)
        if "refused" in reply and not self._counters.release(run_id, taken):
            LOG.info(
                "token slot kept",
                extra={
                    "run_id": run_id,
                    "repository": run.repository,
                    "decision": "kept",
                    "reason": "give_back_failed",
                },
            )
        return reply

    def _listed(self) -> frozenset[str] | None:
        try:
            listed, ignored = self._repositories.read()
        except RepositoriesUnreadableError:
            return None
        if ignored:
            LOG.info("repository list entries ignored", extra={"positions": list(ignored)})
        return listed

    def _counters_of(self, run_id: str, run: RunRecord | None) -> Counters | None:
        if run is None:
            return None
        try:
            return self._counters.read(run_id)
        except StoreError:
            return None

    def _take(self, run_id: str, now: int) -> Slot | Refusal:
        try:
            limit = self._counters.reserve(
                run_id, now, PER_RUN_SECONDS, self._hourly_limit, WINDOW_SECONDS
            )
        except StoreError:
            return Refusal.COUNTER_UNREADABLE
        if isinstance(limit, Slot):
            return limit
        return Refusal.HOURLY_LIMIT if limit == HOURLY else Refusal.RUN_LIMIT

    def _issue(self, run_id: str, repository: str) -> dict[str, str]:
        try:
            key = self._keys.get()
        except AppNotSetUpError:
            return self._refuse(run_id, repository, Refusal.NO_APP)
        except KeyUnreadableError:
            return self._refuse(run_id, repository, Refusal.KEY_UNREADABLE)
        try:
            token, expires_at = self._mint(key, repository)
        except CredentialsRejectedError as error:
            try:
                changed = self._keys.refresh()
            except AppNotSetUpError:
                return self._refuse(run_id, repository, Refusal.NO_APP)
            except KeyUnreadableError:
                return self._refuse(run_id, repository, Refusal.KEY_UNREADABLE)
            if not changed:
                return self._refuse(run_id, repository, Refusal.MINT_FAILED, error)
            try:
                token, expires_at = self._mint(self._keys.get(), repository)
            except Exception as again:
                return self._refuse(run_id, repository, Refusal.MINT_FAILED, again)
        except Exception as error:
            return self._refuse(run_id, repository, Refusal.MINT_FAILED, error)
        LOG.info(
            "token decision",
            extra={"run_id": run_id, "repository": repository, "decision": "allowed"},
        )
        stamp = datetime.fromtimestamp(expires_at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"token": token, "expires_at": stamp, "repository": repository}

    def _mint(self, key: Key, repository: str) -> tuple[str, float]:
        tokens = InstallationTokens(
            AppConfig(key.app_id, NO_KEY, self._api),
            repository,
            _brief_sleep,
            wall=self._clock,
            key=lambda: key.pem,
        )
        return tokens.issued()

    def _refuse(
        self,
        run_id: str | None,
        repository: str | None,
        reason: Refusal,
        error: Exception | None = None,
    ) -> dict[str, str]:
        extra: dict[str, Any] = {
            "run_id": run_id,
            "repository": repository,
            "decision": "refused",
            "reason": reason.value,
        }
        if isinstance(error, ApiError):
            extra["status"] = error.status
        elif error is not None:
            extra["error"] = type(error).__name__
        LOG.info("token decision", extra=extra)
        return {"refused": reason.value}

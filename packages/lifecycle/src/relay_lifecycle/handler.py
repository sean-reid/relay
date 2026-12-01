"""The Lambda entry point: start the worker machine when the store has work.

Run by a five-minute schedule with {"source": "schedule"} and by the API with {"source": "api"}.
It reads the store and never writes it, except the owner alert in the lifecycle record.
"""

import json
import logging
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from relay_domain.lifecycle import LifecycleRecord
from relay_domain.work import NOT_HELD
from relay_lifecycle.aws import WRONG_STATE, Aws, clients
from relay_lifecycle.connection import Store, open_store
from relay_lifecycle.decide import (
    Clear,
    Decision,
    Instance,
    Notice,
    Raise,
    alert_of,
    cleared,
    decide,
    failed_start,
    needs_views,
    parse_limit,
)
from relay_lifecycle.parking import newest_owner_acts
from relay_store.backend import BUCKET, TABLE
from relay_store.errors import DamagedLifecycleError, StoreError, StoreUnavailableError
from relay_store.work_view import StoreViews, store_views

INSTANCE_PARAMETER = "RELAY_INSTANCE_ID_PARAMETER"
LIMIT_PARAMETER = "RELAY_MONTH_LIMIT_PARAMETER"
TOPIC = "RELAY_TOPIC_ARN"
SOURCES = ("schedule", "api")
LOG = logging.getLogger("relay_lifecycle")


def handle(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    source = event.get("source")
    return tick(
        os.environ,
        clients(),
        open_store(os.environ),
        datetime.now(UTC),
        source if source in SOURCES else "unknown",
    )


def tick(
    environ: Mapping[str, str], aws: Aws, store: Store, now: datetime, source: str
) -> dict[str, Any]:
    """One look at the instance and the store, and what it led to. Returns what it saw and did."""
    for name in (INSTANCE_PARAMETER, LIMIT_PARAMETER, TOPIC, TABLE, BUCKET):
        if not environ.get(name):
            raise StoreError(f"{name} is not set")
    instance_id = aws.parameter(environ[INSTANCE_PARAMETER])
    limit = parse_limit(aws.parameter(environ[LIMIT_PARAMETER]))
    instance = aws.instance(instance_id)
    record, damaged = _record(store)
    views, acts = _store(store, instance, record, now)
    decision = decide(instance, record, views, acts, limit, now)
    notice, started, error = decision.notice, False, None
    if decision.start:
        assert instance_id is not None
        error = aws.start(instance_id)
        started = error is None
        if started:
            notice = cleared(record)
        elif error != WRONG_STATE:
            text = f"relay worker could not be started: EC2 refused with {error}."
            notice = failed_start(record, error or "unknown", text, now)
    if not damaged:
        _tell(aws, store, environ[TOPIC], notice, now)
    facts = _facts(source, instance_id, instance, decision, record, views, limit, now)
    facts |= {
        "started": started,
        "start_error": error,
        "notice": _name(notice),
        "lifecycle": "damaged" if damaged else "ok",
    }
    LOG.info(json.dumps(facts, sort_keys=True))
    if damaged:
        raise DamagedLifecycleError("the lifecycle record is damaged and cannot be read")
    return facts


def _record(store: Store) -> tuple[LifecycleRecord | None, bool]:
    try:
        return store.lifecycle.read(), False
    except DamagedLifecycleError:
        return None, True
    except StoreUnavailableError:
        return None, False


def _store(
    store: Store, instance: Instance, record: LifecycleRecord | None, now: datetime
) -> tuple[StoreViews | None, dict[str, datetime | None]]:
    """The views the decision needs, or None; an unreachable store reads as an unreadable one."""
    if not needs_views(instance, record, now):
        return None, {}
    try:
        views = store_views(store.records, store.inputs, store.control, now)
        if record is None or record.sleep is None:
            return views, {}
        return views, newest_owner_acts(store.records, store.control, record.sleep, views, now)
    except StoreUnavailableError:
        return StoreViews((), NOT_HELD, listed=False), {}


def _tell(aws: Aws, store: Store, topic: str, notice: Notice | None, now: datetime) -> None:
    """Send an alert then record it, so a lost record repeats a message and a lost message never."""
    if isinstance(notice, Raise):
        aws.notify(topic, notice.text)
        store.lifecycle.alerted(alert_of(notice, now))
    elif isinstance(notice, Clear):
        store.lifecycle.quiet(now)


def _name(notice: Notice | None) -> str | None:
    if isinstance(notice, Raise):
        return f"raise {notice.kind.value}"
    return None if notice is None else "clear"


def _facts(
    source: str,
    instance_id: str | None,
    instance: Instance,
    decision: Decision,
    record: LifecycleRecord | None,
    views: StoreViews | None,
    limit: Any,
    now: datetime,
) -> dict[str, Any]:
    beat = None if record is None else record.beat
    due = decision.due
    return {
        "source": source,
        "instance": instance_id,
        "state": instance.state.value,
        "reason": decision.reason.value,
        "start": decision.start,
        "work_now": None if due is None else due.now,
        "work_why": None if due is None else due.why.value,
        "work_at": None if due is None or due.at is None else due.at.isoformat(),
        "runs": None if views is None else len(views.views),
        "damaged": None if views is None else len(views.damaged),
        "listed": None if views is None else views.listed,
        "parked": decision.parked,
        "month_held": None if views is None else views.month.holding(now),
        "limit": None if limit is None else str(limit),
        "slept": record is not None and record.sleep is not None,
        "beat_age_s": None if beat is None else int((now - beat.at).total_seconds()),
    }

"""The Lambda entry point: start the worker machine when the store has work.

Run by a five-minute schedule with {"source": "schedule"} and by the API with {"source": "api"}.
It reads the store and never writes it, except the owner alert in the lifecycle record and the time
of an accepted start.
"""

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_domain.lifecycle import Alert, LifecycleRecord
from relay_domain.owed_notices import Owed
from relay_domain.work import NOT_HELD
from relay_lifecycle.aws import Aws, Started, clients
from relay_lifecycle.connection import (
    ManifestUnverifiedError,
    Store,
    StoreClients,
    open_store,
    store_clients,
)
from relay_lifecycle.deadline import TickDeadlineError, tick_budget
from relay_lifecycle.decide import (
    Clear,
    Decision,
    Instance,
    Notice,
    Raise,
    Remember,
    alert_of,
    decide,
    failed_start,
    needs_views,
    parse_limit,
)
from relay_lifecycle.parking import newest_owner_acts
from relay_lifecycle.recover import Recovered, count_resend, forget_owed, record_step, recover
from relay_store.backend import BUCKET, TABLE
from relay_store.budget import remaining, request_budget
from relay_store.errors import DamagedLifecycleError, StoreError
from relay_store.work_view import StoreViews, store_views

INSTANCE_PARAMETER = "RELAY_INSTANCE_ID_PARAMETER"
LIMIT_PARAMETER = "RELAY_MONTH_LIMIT_PARAMETER"
TOPIC = "RELAY_TOPIC_ARN"
SOURCES = ("schedule", "api")
STORE_SECONDS = 12.0
NOTE_SECONDS = 3.0
HOLD_BACK_SECONDS = 8.0
MIN_STORE_SECONDS = 2.0
FAILURES = (StoreError, ValueError, OSError, BotoCoreError)
LOG = logging.getLogger("relay_lifecycle")


_held: list[tuple[Aws, StoreClients]] = []


def _clients() -> tuple[Aws, StoreClients]:
    """The AWS clients, built once for the life of the execution environment."""
    if not _held:
        _held.append((clients(), store_clients(os.environ)))
    return _held[0]


def handle(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    source = event.get("source")
    with tick_budget():
        aws, held = _clients()
        return tick(
            os.environ,
            aws,
            open_store(os.environ, held),
            datetime.now(UTC),
            source if source in SOURCES else "unknown",
        )


def tick(
    environ: Mapping[str, str], aws: Aws, store: Store, now: datetime, source: str
) -> dict[str, Any]:
    """One look at the instance and the store, and what it led to. Returns what it saw and did.

    The order is read, decide, recover a hung machine, start, then alert, all inside one
    deadline (`TICK_SECONDS`). A failure of the store ends in an incomplete reading, so a
    stopped machine still starts, and is raised once the start call was made. A failure to
    describe the instance, or too little time left to read the store, starts nothing and is
    raised at once. A start or an alert that the deadline cuts off is raised after the facts are
    logged; the next tick repeats it.
    """
    with tick_budget():
        return _tick(environ, aws, store, now, source)


def _tick(
    environ: Mapping[str, str], aws: Aws, store: Store, now: datetime, source: str
) -> dict[str, Any]:
    for name in (INSTANCE_PARAMETER, LIMIT_PARAMETER, TOPIC, TABLE, BUCKET):
        if not environ.get(name):
            raise StoreError(f"{name} is not set")
    problems: list[Exception] = []
    try:
        instance_id = aws.parameter(environ[INSTANCE_PARAMETER])
        instance = aws.instance(instance_id)
    except (ClientError, BotoCoreError, TickDeadlineError) as error:
        _log_problem("instance", error)
        raise
    try:
        limit = parse_limit(aws.parameter(environ[LIMIT_PARAMETER]))
    except (ClientError, BotoCoreError, TickDeadlineError) as error:
        _log_problem("limit", error)
        limit = None
    left = remaining()
    assert left is not None
    spare = left - HOLD_BACK_SECONDS
    if spare < MIN_STORE_SECONDS:
        late = TickDeadlineError("too little time was left to read the store")
        _log_problem("store", late)
        raise late
    with request_budget(min(STORE_SECONDS, spare)):
        record, trust = _record(store, problems)
        views, acts, refused = _store(store, instance, record, now, problems)
    decision = decide(instance, record, views, acts, limit, now, refused)
    notice = decision.notice if trust == "ok" else None
    recovered = None
    if trust == "ok" and instance_id is not None:
        recovered = recover(
            aws, store, instance_id, instance, record, now, problems, HOLD_BACK_SECONDS
        )
        if recovered.notice is not None:
            notice = recovered.notice
        elif recovered.hold and isinstance(notice, Clear):
            notice = None
    started, refusal = False, None
    if decision.start:
        assert instance_id is not None
        try:
            result = aws.start(instance_id)
        except TickDeadlineError as error:
            _log_problem("start", error)
            problems.append(error)
            result = Started("tick_deadline", True)
        refusal, started = result.error, result.error is None
        if started:
            _note_start(store, now)
        if started and trust == "ok":
            notice = decision.started
        elif not started and not result.settles and trust == "ok":
            text = f"relay worker could not be started: EC2 refused with {refusal}."
            notice = failed_start(record, refusal or "unknown", text, now)
    facts = _facts(source, instance_id, instance, decision, record, views, limit, now)
    facts["refused"] = list(refused)
    facts |= {
        "started": started,
        "start_error": refusal,
        "notice": _name(notice),
        "recovery": None if recovered is None else recovered.step,
        "lifecycle": trust,
        "problems": [type(problem).__name__ for problem in problems],
    }
    LOG.info(json.dumps(facts, sort_keys=True))
    notice, owed = _before_tell(store, recovered, notice, now)
    _tell(aws, store, environ[TOPIC], notice, now)
    if owed is not None:
        forget_owed(store, owed, now)
    if recovered is not None and recovered.pending is not None:
        record_step(store, recovered.pending, problems)
    if problems:
        raise problems[0]
    return facts


def _note_start(store: Store, now: datetime) -> None:
    """Record the accepted start for the dashboard. It runs inside the time the alert does not
    need, and a failure is one line in the log: the start and its alert never wait on it."""
    left = remaining()
    spare = None if left is None else left - HOLD_BACK_SECONDS
    if spare is not None and spare < 1.0:
        LOG.warning("start: too little time was left to record it")
        return
    try:
        with tick_budget(NOTE_SECONDS if spare is None else min(NOTE_SECONDS, spare)):
            store.lifecycle.start_requested(now)
    except (*FAILURES, TickDeadlineError) as error:
        _log_problem("start record", error)


def _before_tell(
    store: Store, recovered: Recovered | None, notice: Notice | None, now: datetime
) -> tuple[Notice | None, Owed | None]:
    """The notice to send and the owed stop to forget once it is out. A notice another message took
    the tick from leaves the stop owed; a resend that could not be counted is not sent."""
    if recovered is None or recovered.owed is None:
        return notice, None
    if recovered.notice is not None and notice is not recovered.notice:
        return notice, None
    if recovered.resend and not count_resend(store, recovered.owed, now):
        return None, None
    return notice, recovered.owed


def _log_problem(what: str, error: Exception) -> None:
    LOG.error("%s failed: %s: %s", what, type(error).__name__, str(error)[:200])


def _record(store: Store, problems: list[Exception]) -> tuple[LifecycleRecord | None, str]:
    """The lifecycle record and whether it can be trusted: ok, damaged, or unreadable."""
    try:
        return store.lifecycle.read(), "ok"
    except DamagedLifecycleError as error:
        problems.append(error)
        return None, "damaged"
    except FAILURES as error:
        _log_problem("record", error)
        problems.append(error)
        return None, "unreadable"


def _store(
    store: Store,
    instance: Instance,
    record: LifecycleRecord | None,
    now: datetime,
    problems: list[Exception],
) -> tuple[StoreViews | None, dict[str, datetime | None], tuple[str, ...]]:
    """The views the decision needs, or None, the owner's acts, and the runs whose manifest was
    refused. A store that cannot be read gives an incomplete listing, which reads as work."""
    if not needs_views(instance, record, now):
        return None, {}, ()
    store.inputs.refused.clear()
    store.inputs.unverified.clear()
    try:
        found = store_views(store.records, store.inputs, store.control, now)
    except FAILURES as error:
        _log_problem("store", error)
        problems.append(error)
        return StoreViews((), NOT_HELD, listed=False), {}, ()
    views, refused, unverified = _without_refused(store, found)
    if unverified:
        problems.append(
            ManifestUnverifiedError(f"{unverified} runs have a manifest that could not be checked")
        )
    if record is None or record.sleep is None:
        return views, {}, refused
    try:
        acts = newest_owner_acts(store.records, store.control, record.sleep, views, now)
    except FAILURES as error:
        _log_problem("owner acts", error)
        problems.append(error)
        acts = {}
    return views, acts, refused


def _without_refused(store: Store, views: StoreViews) -> tuple[StoreViews, tuple[str, ...], int]:
    """Move the runs whose manifest failed its check or could not be read to check it out of
    `damaged`, so neither starts the machine. Returns the refused run ids and the number that
    could not be checked."""
    refused = store.inputs.refused
    unverified = store.inputs.unverified
    if not refused and not unverified:
        return views, (), 0
    named: list[str] = []
    damaged: list[str] = []
    cannot = 0
    for run_id in views.damaged:
        try:
            revision = store.records.run(run_id).input_revision
        except FAILURES:
            damaged.append(run_id)
            continue
        if revision in refused:
            named.append(run_id)
        elif revision in unverified:
            cannot += 1
        else:
            damaged.append(run_id)
    return replace(views, damaged=tuple(damaged)), tuple(named), cannot


def _tell(aws: Aws, store: Store, topic: str, notice: Notice | None, now: datetime) -> None:
    """Send an alert then record it, so a lost record repeats a message and a lost message never."""
    if isinstance(notice, Raise):
        aws.notify(topic, notice.text)
        store.lifecycle.alerted(alert_of(notice, now))
    elif isinstance(notice, Remember):
        store.lifecycle.alerted(Alert(kind=notice.kind, at=now, key=notice.key))
    elif isinstance(notice, Clear):
        store.lifecycle.quiet(now)


def _name(notice: Notice | None) -> str | None:
    if isinstance(notice, Raise):
        return f"raise {notice.kind.value}"
    if isinstance(notice, Remember):
        return "remember"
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

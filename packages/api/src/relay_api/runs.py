"""Reading runs: lists, one run, its events, its report."""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Response

from relay_api.breaker_view import breaker_view
from relay_api.deps import Services, Stores
from relay_api.errors import LOG, ApiError
from relay_api.estimate_view import estimate_of
from relay_api.live_view import listed_live, live_view
from relay_api.reports import (
    build_report,
    carry_view,
    detail,
    held_control,
    render_report,
    run_hints_and_live,
    run_questions,
    unreadable_detail,
)
from relay_domain.events import Event
from relay_domain.identifiers import RUN_ID_PATTERN, Sha256
from relay_domain.runs import IdempotencyKey, RunRecord
from relay_domain.states import RunState
from relay_store.errors import (
    DamagedManifestError,
    DamagedRecordError,
    UnknownInputsError,
    UnknownRunError,
)
from relay_store.records import LIST_LIMIT_MAX

DEFAULT_LIMIT = 50
FILTER_PAGES = 10
router = APIRouter()
_RUN_ID = re.compile(RUN_ID_PATTERN)
Limit = Annotated[int, Query(ge=1, le=LIST_LIMIT_MAX)]


def known_record(stores: Stores, run_id: str) -> RunRecord:
    if not _RUN_ID.fullmatch(run_id):
        raise UnknownRunError(run_id)
    return stores.records.run(run_id)


def known_run(stores: Stores, run_id: str) -> str:
    return known_record(stores, run_id).run_id


@router.get("/health")
def health(stores: Stores) -> dict[str, str]:
    return {"version": stores.version}


@router.get("/runs")
def list_runs(
    stores: Stores,
    limit: Limit = DEFAULT_LIMIT,
    before: str | None = None,
    state: Annotated[list[RunState] | None, Query()] = None,
) -> dict[str, Any]:
    """Newest first, each run beside its summary, which is null for a run that has none. A run
    with a task under way also has `live`, what its running attempts have spent.

    With `state`, a page may hold fewer than `limit` runs while `next` is set. `damaged`, present only when
    it is not empty, names the runs on the pages read whose record cannot be loaded; they are in no filter and not in `items`.
    """
    wanted = set(state or ())
    page = stores.records.runs(limit, before)
    runs = [run for run in page.runs if not wanted or run.state in wanted]
    damaged = list(page.damaged)
    scanned = 1
    while wanted and not runs and page.next is not None and scanned < FILTER_PAGES:
        page = stores.records.runs(limit, page.next)
        runs = [run for run in page.runs if run.state in wanted]
        damaged.extend(page.damaged)
        scanned += 1
    summaries = stores.records.summaries([run.run_id for run in runs])
    live = listed_live(stores.records, runs, summaries)
    body: dict[str, Any] = {
        "items": [
            {
                "run": run.model_dump(mode="json"),
                "summary": summary.model_dump(mode="json")
                if (summary := summaries.get(run.run_id))
                else None,
                **({"live": live[run.run_id]} if run.run_id in live else {}),
            }
            for run in runs
        ],
        "next": page.next,
    }
    if damaged:
        body["damaged"] = damaged
    return body


@router.get("/runs/lookup")
def lookup(stores: Stores, key: IdempotencyKey, content_sha256: Sha256) -> dict[str, Any]:
    run = stores.records.existing(key, content_sha256)
    if run is None:
        raise ApiError(404, "unknown_run", "No run was queued under that key.")
    return {"run": run.model_dump(mode="json")}


@router.get("/runs/{run_id}")
def get_run(run_id: str, stores: Stores) -> dict[str, Any]:
    try:
        run = known_record(stores, run_id)
    except DamagedRecordError as error:
        return _unreadable(stores, error, run_id, "record")
    try:
        return _detail(stores, run)
    except (DamagedManifestError, UnknownInputsError) as error:
        return _unreadable(stores, error, run.run_id, "manifest", run)
    except DamagedRecordError as error:
        return _unreadable(stores, error, run.run_id, "records", run)


def _unreadable(
    stores: Services, error: Exception, run_id: str, part: str, run: RunRecord | None = None
) -> dict[str, Any]:
    LOG.error("store failure: %s", type(error).__name__)
    return unreadable_detail(stores, run_id, part, run)


def _detail(stores: Services, run: RunRecord) -> dict[str, Any]:
    known = run.run_id
    data = build_report(stores, known, brief=True)
    hints, live = run_hints_and_live(stores, known)
    return detail(
        data,
        stores.records.publish_request(known),
        run_questions(stores, known),
        *held_control(stores, known),
        carry_view(stores, data),
        estimate_of(stores, run) if stores.pass_chance is not None else None,
        hints,
        breaker_view(stores, data),
        live_view(data, live),
    )


@router.get("/runs/{run_id}/events")
def events(
    run_id: str,
    stores: Stores,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Limit = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Oldest first. `next` is the cursor to poll with: pass it as `after` to get only later events."""
    held: tuple[Event, ...] = stores.records.events(known_run(stores, run_id))
    page = held[after : after + limit]
    return {
        "items": [event.model_dump(mode="json") for event in page],
        "next": str(after + len(page)),
    }


@router.get("/runs/{run_id}/report", response_model=None)
def get_report(
    run_id: str, stores: Stores, accept: Annotated[str, Header()] = "application/json"
) -> Response | dict[str, Any]:
    data = build_report(stores, known_run(stores, run_id))
    types = [part.split(";")[0].strip().lower() for part in accept.split(",")]
    if "text/markdown" in types and (
        "application/json" not in types
        or types.index("text/markdown") < types.index("application/json")
    ):
        return Response(render_report(data), media_type="text/markdown; charset=utf-8")
    return data

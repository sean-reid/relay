"""The report and run detail, built the way the CLI builds them for the file store."""

from collections.abc import Iterable
from typing import Any

from relay_api.deps import Services
from relay_domain.carry import CARRY_FILE, CarryRecord
from relay_domain.control import RunControl, pending
from relay_domain.loading import load_json
from relay_domain.money import format_usd
from relay_domain.progress import LiveStatus
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, is_terminal
from relay_domain.text import shown
from relay_store import report
from relay_store.control_rules import ensure_cancellable
from relay_store.errors import (
    DamagedControlError,
    StoreError,
    StoreUnavailableError,
    UncancellableError,
)

DAMAGED = "damaged"


def build_report(stores: Services, run_id: str, *, brief: bool = False) -> dict[str, Any]:
    """The single place the API reads evidence for a report; it takes what `build` takes."""
    return report.build(
        stores.records,
        stores.inputs,
        stores.evidence,
        run_id,
        stores.digested,
        brief=brief,
        memo=stores.held_out,
    )


def render_report(data: dict[str, Any]) -> str:
    return report.render(data)


def damaged_list(found: Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"run_id": run_id, "question_id": question_id} for run_id, question_id in found]


def run_questions(stores: Services, run_id: str) -> dict[str, Any]:
    """The run's questions, answered ones too, and those that could not be read."""
    return {
        "items": [q.model_dump(mode="json") for q in stores.records.questions(run_id)],
        "damaged": damaged_list(
            (run_id, question_id) for question_id in stores.records.damaged_questions(run_id)
        ),
    }


def run_hints_and_live(
    stores: Services, run_id: str
) -> tuple[list[dict[str, Any]], tuple[LiveStatus, ...]]:
    """The run's hints, delivered or not, oldest first, and its live records, in one read."""
    hints, live = stores.records.hints_and_live(run_id)
    return [hint.model_dump(mode="json") for hint in hints], live


def held_control(stores: Services, run_id: str) -> tuple[RunControl | None, bool]:
    """The run's control, and whether it is stored in a form that cannot be read."""
    try:
        return stores.control.control(run_id), False
    except DamagedControlError:
        return None, True


def unreadable_detail(
    stores: Services, run_id: str, part: str, run: RunRecord | None = None
) -> dict[str, Any]:
    """Run detail when a stored part of the run does not load: `part` is "record", "manifest" or
    "records", the run's task, attempt and other records.

    `run` is the run's record when that loads. Its state reads "damaged" and `unreadable.state`
    keeps the stored one. Without the record only the run id is known, and nothing else is read.
    """
    control, control_damaged = (None, False) if run is None else held_control(stores, run_id)
    return {
        "run": {
            **({"run_id": run_id} if run is None else run.model_dump(mode="json")),
            "state": DAMAGED,
        },
        "unreadable": {
            "part": part,
            "state": None if run is None else run.state.value,
            "cancel": run is not None and not control_damaged and _cancellable(stores, run),
        },
        "tasks": [],
        "candidate": None,
        "pull_request": None,
        "publish_request": None,
        "control": None if control is None or run is None else control_view(control, run.state),
        "control_damaged": control_damaged,
        "questions": [],
        "damaged": [],
        "hints": [],
    }


def _cancellable(stores: Services, run: RunRecord) -> bool:
    if is_terminal(run.state):
        return False
    try:
        ensure_cancellable(stores.records, run.run_id)
    except UncancellableError:
        return False
    return True


def control_view(control: RunControl, state: RunState) -> dict[str, Any]:
    """The stored control and whether the controller still has to move the run to carry it out."""
    return {**control.model_dump(mode="json"), "pending": pending(control, state)}


def carry_view(stores: Services, data: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    """What the run's carry record says it took over and what it reopened, and whether the record
    the run has cannot be read. A run with no carry record has neither. A store that cannot
    answer raises."""
    revision = data["run"]["input_revision"]
    if all(entry.path != CARRY_FILE for entry in stores.inputs.index(revision).files):
        return None, False
    try:
        text = stores.inputs.input_file(revision, CARRY_FILE).read_text("utf-8")
        record = CarryRecord.model_validate(load_json(text))
    except StoreUnavailableError:
        raise
    except (StoreError, ValueError, OSError):
        return None, True
    return {
        "from_run": record.from_run,
        "merge_untried": record.merge_untried,
        "carried": [
            {
                "id": item.id,
                "from_run": item.source.run_id,
                "from_task": item.source.task_id,
                "attempt": item.source.attempt_id,
                "spent_usd": None if not item.spent_usd else format_usd(item.spent_usd),
            }
            for item in record.every_carried()
        ],
        "reopened": [
            {"id": item.id, "reason": shown(item.reason)}
            for item in record.every_open()
            if item.changed
        ]
        + _reopened_at_start(data, {item.id for item in record.every_open() if item.changed}),
    }, False


def _reopened_at_start(data: dict[str, Any], listed: set[str]) -> list[dict[str, str]]:
    """The tasks the run could not take over when it started, with the reason its record keeps."""
    return [
        {"id": task["id"], "reason": shown(task["record"]["reopened"])}
        for task in data["tasks"]
        if task["record"] and task["record"].get("reopened") and task["id"] not in listed
    ]


def detail(
    data: dict[str, Any],
    request: PublishRequest | None,
    asked: dict[str, Any],
    control: RunControl | None,
    control_damaged: bool,
    carry: tuple[dict[str, Any] | None, bool] = (None, False),
    estimate: dict[str, Any] | None = None,
    hints: list[dict[str, Any]] | None = None,
    breaker: dict[str, Any] | None = None,
    live: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run detail: the report's parts, the publish request, the control, and the questions.

    The escalation settings and pool are there only when the manifest has the block, `carry` only
    when the run carries tasks from an earlier one, and `estimate` only when the deployment shows
    pass chances and the run was submitted with one. `carry_damaged` is there, true, when the run
    has a carry record that cannot be read. `breaker` is there only when the run has a breaker
    budget and a record of what the step found, and `live` only while a running attempt has one.

    A control that cannot be read is null and flagged in `control_damaged`; `damaged` names
    questions only.
    """
    found = {key: data[key] for key in ("run", "tasks", "candidate", "pull_request")}
    return {
        **found,
        **({"escalation": data["escalation"]} if "escalation" in data else {}),
        **({} if estimate is None else {"estimate": estimate}),
        **({} if carry[0] is None else {"carry": carry[0]}),
        **({"carry_damaged": True} if carry[1] else {}),
        **({} if breaker is None else {"breaker": breaker}),
        **({"live": live} if live else {}),
        "publish_request": None if request is None else request.model_dump(mode="json"),
        "control": None
        if control is None
        else control_view(control, RunState(data["run"]["state"])),
        "control_damaged": control_damaged,
        "questions": asked["items"],
        "damaged": asked["damaged"],
        "hints": hints or [],
    }

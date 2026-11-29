"""Every move is written ahead, so a stop at any point rolls forward to a whole move.

A move first writes `pending.json` next to its record, holding the new record and its event.
Recovery finishes whatever a stop left: it appends the event unless the log already ends with
it for that entity, writes the record, and removes the file.
"""

import json
import os
from pathlib import Path

from relay_domain.base import Contract
from relay_domain.events import EntityKind, Event
from relay_domain.runs import RunRecord
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.fsio import dump, replace, sync

PENDING = "pending.json"
EVENTS = "events.jsonl"
RECORDS: dict[EntityKind, tuple[str, type[Contract]]] = {
    EntityKind.RUN: ("run.json", RunRecord),
    EntityKind.TASK: ("task.json", TaskRecord),
    EntityKind.ATTEMPT: ("attempt.json", AttemptRecord),
}


def read_events(run_directory: Path) -> list[Event]:
    """The events of a run. A last line a stop cut short is not an event."""
    try:
        data = (run_directory / EVENTS).read_bytes()
    except FileNotFoundError:
        return []
    whole = data[: data.rfind(b"\n") + 1]
    return [Event.model_validate_json(line) for line in whole.splitlines() if line]


def write_pending(directory: Path, record: Contract, event: Event) -> None:
    body = {"record": record.model_dump(mode="json"), "event": event.model_dump(mode="json")}
    replace(directory / PENDING, json.dumps(body, sort_keys=True).encode())


def append_event(run_directory: Path, event: Event) -> None:
    with (run_directory / EVENTS).open("ab") as file:
        file.write(event.model_dump_json().encode() + b"\n")
        file.flush()
        os.fsync(file.fileno())


def replace_record(path: Path, record: Contract) -> None:
    replace(path, dump(record))


def clear(directory: Path) -> None:
    (directory / PENDING).unlink()
    sync(directory)


def recover(run_directory: Path) -> None:
    """Cut a torn last line off the log and finish every move a stop left half done."""
    log = run_directory / EVENTS
    if log.exists():
        data = log.read_bytes()
        whole = data[: data.rfind(b"\n") + 1]
        if len(whole) != len(data):
            with log.open("r+b") as file:
                file.truncate(len(whole))
                file.flush()
                os.fsync(file.fileno())
    for pending in sorted(run_directory.rglob(PENDING)):
        if pending.relative_to(run_directory).parts[0] != "stack":
            _finish(run_directory, pending)


def _finish(run_directory: Path, pending: Path) -> None:
    body = json.loads(pending.read_text("utf-8"))
    event = Event.model_validate(body["event"])
    name, model = RECORDS[event.entity]
    same = [
        earlier
        for earlier in read_events(run_directory)
        if (earlier.entity, earlier.task_id, earlier.attempt_id)
        == (event.entity, event.task_id, event.attempt_id)
    ]
    if not same or same[-1].event_id != event.event_id:
        append_event(run_directory, event)
    replace_record(pending.parent / name, model.model_validate(body["record"]))
    clear(pending.parent)

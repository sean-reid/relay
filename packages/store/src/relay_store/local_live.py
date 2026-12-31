"""The live records of a run on local disk, one file a task under `runs/<run id>/live/`."""

from pathlib import Path

from relay_domain.progress import LiveStatus
from relay_store.fsio import dump, replace

DIRECTORY = "live"


def write(run_directory: Path, status: LiveStatus) -> None:
    target = run_directory / DIRECTORY / f"{status.task_id}.json"
    target.parent.mkdir(exist_ok=True)
    replace(target, dump(status))


def scan(run_directory: Path) -> tuple[LiveStatus, ...]:
    found: list[LiveStatus] = []
    for path in sorted((run_directory / DIRECTORY).glob("*.json")):
        try:
            found.append(LiveStatus.model_validate_json(path.read_text("utf-8")))
        except (ValueError, OSError):
            continue
    return tuple(found)

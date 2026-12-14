"""The hints of a run on local disk, one file each under `runs/<run id>/hints/`."""

from pathlib import Path

from relay_domain.hints import Hint
from relay_store.fsio import dump, replace
from relay_store.hint_rules import HINT_ID

DIRECTORY = "hints"


def path_of(run_directory: Path, hint_id: str) -> Path:
    return run_directory / DIRECTORY / f"{hint_id}.json"


def read_one(run_directory: Path, hint_id: str) -> Hint | None:
    """The hint, None when there is none, the id is not one a hint can have, or it does not
    load."""
    if HINT_ID.fullmatch(hint_id) is None:
        return None
    try:
        return Hint.model_validate_json(path_of(run_directory, hint_id).read_text("utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None


def scan(run_directory: Path) -> tuple[Hint, ...]:
    """The run's hints that load, oldest first."""
    found: list[Hint] = []
    for path in sorted((run_directory / DIRECTORY).glob("*.json")):
        try:
            found.append(Hint.model_validate_json(path.read_text("utf-8")))
        except (ValueError, OSError):
            continue
    return tuple(sorted(found, key=lambda hint: (hint.given_at, hint.hint_id)))


def write(run_directory: Path, hint: Hint) -> None:
    target = path_of(run_directory, hint.hint_id)
    target.parent.mkdir(exist_ok=True)
    replace(target, dump(hint))

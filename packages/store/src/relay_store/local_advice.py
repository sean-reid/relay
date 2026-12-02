"""The routing advice of a run on local disk: `advice.json` in the run's directory."""

from pathlib import Path

from relay_domain.advice import AdviceRecord
from relay_store.errors import DamagedAdviceError
from relay_store.fsio import dump, replace

FILE = "advice.json"


def read(run_directory: Path) -> AdviceRecord | None:
    try:
        found = AdviceRecord.model_validate_json((run_directory / FILE).read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        found = None
    if found is None or found.run_id != run_directory.name:
        raise DamagedAdviceError(
            f"the advice of run {run_directory.name} is damaged and cannot be read"
        )
    return found


def write_once(run_directory: Path, advice: AdviceRecord) -> bool:
    """Write the record unless the run has a file already. The caller holds the run's lock."""
    path = run_directory / FILE
    if path.exists():
        return False
    replace(path, dump(advice))
    return True

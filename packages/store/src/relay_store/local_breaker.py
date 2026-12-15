"""The breaker's findings for a run on local disk: `breaker.json` in the run's directory."""

from pathlib import Path

from relay_domain.breaker import BreakerRecord
from relay_store.errors import DamagedBreakerError
from relay_store.fsio import dump, replace

FILE = "breaker.json"


def read(run_directory: Path) -> BreakerRecord | None:
    try:
        found = BreakerRecord.model_validate_json((run_directory / FILE).read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        found = None
    if found is None or found.run_id != run_directory.name:
        raise DamagedBreakerError(f"the breaker record of run {run_directory.name} is damaged")
    return found


def write_once(run_directory: Path, record: BreakerRecord) -> bool:
    """Write the record unless the run has a file already. The caller holds the run's lock."""
    path = run_directory / FILE
    if path.exists():
        return False
    replace(path, dump(record))
    return True

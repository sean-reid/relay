"""Write the summaries runs made before summaries existed do not have."""

from collections.abc import Callable

from relay_store.backend import Backend
from relay_store.errors import StoreError
from relay_store.records import LIST_LIMIT_MAX
from relay_store.summary import refresh


def backfill(backend: Backend, everything: bool, say: Callable[[str], None] = print) -> int:
    """Summarise each run that has no summary, or every run when `everything`, one line per run.

    Returns how many runs could not be summarised.
    """
    failed = 0
    before = None
    while True:
        try:
            page = backend.records.runs(LIST_LIMIT_MAX, before)
            held = backend.records.summaries([run.run_id for run in page.runs])
        except (StoreError, ValueError) as error:
            say(f"the runs could not be listed: {_why(error)}")
            return failed + 1
        for run_id in page.damaged:
            failed += 1
            say(f"run {run_id}  not summarised (its record cannot be read)")
        for run in page.runs:
            if run.run_id in held and not everything:
                say(f"run {run.run_id}  has a summary")
                continue
            problem = refresh(backend.records, backend.evidence, run.run_id)
            if problem is None:
                say(f"run {run.run_id}  summarised")
            else:
                failed += 1
                say(f"run {run.run_id}  not summarised ({problem})")
        if page.next is None:
            return failed
        before = page.next


def _why(error: Exception) -> str:
    """The store's own words for a damaged record, which name only the run; else the type."""
    return (
        str(error)
        if isinstance(error, StoreError) and "is damaged" in str(error)
        else type(error).__name__
    )

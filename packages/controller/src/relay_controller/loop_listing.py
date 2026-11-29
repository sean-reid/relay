"""The runs the loop works, listed so that one damaged record skips its run and nothing else."""

from relay_domain.runs import RunRecord
from relay_store.backend import Backend
from relay_store.errors import StoreError
from relay_store.local import RUN_PATTERN
from relay_store.records import every_run


def list_runs(backend: Backend) -> tuple[list[RunRecord], list[str]]:
    """Every run, and the ids of the runs whose record does not load.

    The listing failing for any reason but a damaged record raises. A damaged record is only
    told apart on the file store, where each run's directory can be read on its own.
    """
    try:
        return list(every_run(backend.records)), []
    except StoreError:
        if not backend.scratch.journaled:
            raise
    runs: list[RunRecord] = []
    damaged: list[str] = []
    root = backend.scratch.runs
    for directory in sorted(root.glob("*")) if root.is_dir() else ():
        if RUN_PATTERN.fullmatch(directory.name) and directory.is_dir():
            try:
                runs.append(backend.records.run(directory.name))
            except (StoreError, ValueError):
                damaged.append(directory.name)
    return runs, damaged

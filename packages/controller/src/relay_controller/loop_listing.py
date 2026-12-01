"""The runs the loop works, listed so that one damaged record skips its run and nothing else."""

from relay_domain.runs import RunRecord
from relay_store.backend import Backend
from relay_store.reading import list_runs as listed


def list_runs(backend: Backend) -> tuple[list[RunRecord], list[str]]:
    """Every run, and the ids of the runs whose record does not load."""
    return listed(backend.records, backend.scratch)

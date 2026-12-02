"""One time budget a caller can give to every store call made on its behalf.

A request that makes several store calls sets it once; each call then ends by the earlier of
its own deadline and what is left of the budget.
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_END: ContextVar[float | None] = ContextVar("relay_store_budget_end", default=None)


@contextmanager
def request_budget(seconds: float) -> Iterator[None]:
    """Give every store call made inside the block, and the threads it starts through the
    context, `seconds` in all."""
    token = _END.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _END.reset(token)


def remaining() -> float | None:
    """Seconds left in the budget, or None when the caller set none."""
    end = _END.get()
    return None if end is None else end - time.monotonic()


def clip(deadline: float) -> float:
    """`deadline`, or the end of the budget if that comes first."""
    end = _END.get()
    return deadline if end is None else min(deadline, end)

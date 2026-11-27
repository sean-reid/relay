"""One bounded pool for the reads a route fans out, each keeping the request's store budget."""

import contextvars
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor

WORKERS = 8


def fan_out[T, R](work: Callable[[T], R], items: Iterable[T]) -> list[R]:
    """`work` over `items` in order, at most WORKERS at once; the first failure is raised."""
    with ThreadPoolExecutor(WORKERS) as pool:
        jobs = [pool.submit(contextvars.copy_context().run, work, item) for item in items]
        return [job.result() for job in jobs]

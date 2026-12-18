"""One lock for a hold object that slot threads write and the loop's thread reads."""

import functools
from collections.abc import Callable
from typing import Any


def synchronized[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    """Run the method holding `self._lock`, which the class makes a reentrant lock."""

    @functools.wraps(method)
    def locked(*args: P.args, **named: P.kwargs) -> R:
        owner: Any = args[0]
        with owner._lock:
            return method(*args, **named)

    return locked

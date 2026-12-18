"""The labels every container and network the sandbox creates carries."""

import contextlib
import contextvars
import hashlib
import socket
import threading
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path

__all__ = [
    "ATTEMPT",
    "INSTANCE",
    "SANDBOX",
    "STORE",
    "attempt_key",
    "attempting",
    "label_options",
    "live_attempts",
    "sandbox_labels",
    "store_label",
]

SANDBOX = "relay.sandbox"
STORE = "relay.store"
INSTANCE = "relay.instance"
ATTEMPT = "relay.attempt"
THIS_PROCESS = uuid.uuid4().hex

_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("attempt", default=None)
_live: Counter[str] = Counter()
_guard = threading.Lock()


def attempt_key(run_id: str, attempt_id: str) -> str:
    """The attempt label value: attempt ids repeat from run to run, so the run id is part of it."""
    return f"{run_id}/{attempt_id}"


@contextlib.contextmanager
def attempting(key: str) -> Iterator[None]:
    """Mark `key` live in this process; containers and networks created in this thread inside
    the block carry it as their attempt label."""
    with _guard:
        _live[key] += 1
    token = _current.set(key)
    try:
        yield
    finally:
        _current.reset(token)
        with _guard:
            _live[key] -= 1
            if not _live[key]:
                del _live[key]


def live_attempts() -> frozenset[str]:
    """The attempt keys running in this process now."""
    with _guard:
        return frozenset(_live)


def store_label(root: Path) -> str:
    """Sixteen hex digits naming this machine's store at `root`."""
    text = f"{socket.gethostname()}\0{root.resolve()}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def sandbox_labels(root: Path) -> dict[str, str]:
    """The store label for the scratch root and the instance label of this process."""
    return {STORE: store_label(root), INSTANCE: THIS_PROCESS}


def label_options(labels: Mapping[str, str] | None) -> list[str]:
    """The `--label` arguments for a sandbox object: `relay.sandbox=1`, the attempt in progress in
    this thread, and any `labels`."""
    key = _current.get()
    merged = {**(labels or {}), **({} if key is None else {ATTEMPT: key}), SANDBOX: "1"}
    return [item for key, value in merged.items() for item in ("--label", f"{key}={value}")]

"""The worker's half of the idle exit: what is flushed before it, and the sleep record it leaves."""

import contextlib
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from importlib import metadata
from pathlib import Path

from relay_controller.idling import IDLE, IdleExit, Sleeping
from relay_domain.lifecycle import RELEASE_PATTERN, HostUpdate, Sleep
from relay_store.backend import Backend
from relay_store.evidence import EvidenceStore, FileEvidence
from relay_store.lifecycle import LifecycleRecords
from relay_store.scratch import Scratch
from relay_worker.evidence_sync import upload_missing

RELEASE_VARIABLE = "RELAY_RELEASE"
HOST_UPDATE_VARIABLE = "RELAY_HOST_UPDATE"
NO_RELEASE = "0.0.0"

__all__ = ["HOST_UPDATE_VARIABLE", "RELEASE_VARIABLE", "flushing", "idle_exit", "woke"]


class LockLostError(Exception):
    """The store's loop lock is no longer held, so no sleep may be recorded."""


def release_of(environ: Mapping[str, str], prefix: Path | None = None) -> str:
    """The release this process runs: `RELAY_RELEASE`, else the name of the release directory
    the interpreter's environment sits in, else the installed version."""
    candidates = [
        environ.get(RELEASE_VARIABLE, ""),
        (Path(sys.prefix) if prefix is None else prefix).resolve().parent.name,
    ]
    with contextlib.suppress(metadata.PackageNotFoundError):
        candidates.append(metadata.version("relay-worker"))
    return next((name for name in candidates if re.fullmatch(RELEASE_PATTERN, name)), NO_RELEASE)


def host_update_of(environ: Mapping[str, str]) -> HostUpdate:
    """What the host's update units left in the environment; `ok` when they left nothing usable."""
    try:
        return HostUpdate(environ.get(HOST_UPDATE_VARIABLE, HostUpdate.OK.value))
    except ValueError:
        return HostUpdate.OK


def woke(
    lifecycle: LifecycleRecords, clock: Callable[[], datetime], warn: Callable[[str], None]
) -> None:
    """Clear the last sleep and beat as the loop starts; a store that refuses is told, not fatal."""
    try:
        lifecycle.woke(clock())
    except Exception as error:
        warn(f"loop: the lifecycle record was not cleared at the start ({type(error).__name__})")


def flushing(
    scratch: Scratch,
    evidence: EvidenceStore,
    closers: Sequence[tuple[str, Callable[[], object]]],
    warn: Callable[[str], None],
) -> Callable[[], None]:
    """The steps before an idle exit, in order: upload the evidence the store lacks, then each of
    `closers`. A step that fails is told and the next still runs."""

    def upload() -> None:
        behind = upload_missing(FileEvidence(scratch), evidence)
        if behind.unusable or behind.unsent:
            warn(
                f"loop: {len(behind.unsent)} evidence files were not uploaded and "
                f"{len(behind.unusable)} cannot be used"
            )

    def flush() -> None:
        for name, step in (("uploading evidence", upload), *closers):
            try:
                step()
            except Exception as error:
                warn(f"loop: {name} before the idle exit failed ({type(error).__name__})")

    return flush


def idle_exit(
    backend: Backend,
    *,
    after: float,
    min_uptime: float,
    started: float,
    month_limit_usd: Decimal,
    flush: Callable[[], None],
    lock_lost: Callable[[datetime], bool],
    environ: Mapping[str, str] = os.environ,
) -> IdleExit:
    """The idle exit with the sleep record it writes: the loop's own facts, this process's
    release and limit, and what the host's update units reported. It writes nothing once the
    store's loop lock is lost."""

    def record(sleeping: Sleeping, now: datetime) -> None:
        if lock_lost(now):
            raise LockLostError("the store lock is not held")
        backend.lifecycle.sleep(
            Sleep(
                slept_at=now,
                wake_at=sleeping.wake_at,
                cutover_at=sleeping.cutover_at,
                parked=sleeping.parked,
                release=release_of(environ),
                limit_usd=month_limit_usd,
                status=IDLE,
                host_update=host_update_of(environ),
            ),
            now,
        )

    return IdleExit(after, min_uptime, started, flush, record)

"""Finalise the evidence of attempts that were killed, from the request journals they left.

A provisional evidence file counts the whole task budget as held. When the attempt's gateway
journaled its requests, the journal says what was really settled and what is still held, and
this module writes that as the attempt's final record. It runs only while the invocation holds
the worker lock, because an attempt of another invocation would look killed to it.
"""

import fcntl
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from relay_domain.money import format_usd, from_nanos
from relay_gateway.admission import attempt_scope
from relay_gateway.journal import Folded, fold
from relay_store.errors import StoreError
from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence, names, parse, read_bytes
from relay_store.scratch import Scratch
from relay_worker.models import Evidence, encode_evidence
from relay_worker.request_journal import journal_beside

JOURNAL_CAP = 64 << 20
RECOVERED_DETAIL = "the attempt was killed; its spend was recovered from its request journal"


class LockNotHeldError(RuntimeError):
    pass


class Invocation:
    """Proof that this process holds the worker lock of one scratch root.

    Only `relay_worker.run` makes one, when it takes the lock, and marks it released when the
    lock goes.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.held = True


@dataclass(frozen=True)
class Recovered:
    """The evidence files recovery finalised, left as they were, and found damaged."""

    finalised: tuple[str, ...] = ()
    left: tuple[str, ...] = ()
    damaged: tuple[str, ...] = ()


def recover_attempts(
    scratch: Scratch, say: Callable[[str], None], invocation: Invocation
) -> Recovered:
    """Replace each killed attempt's provisional evidence with a record built from its journal.

    A provisional file with no journal predates journaling and keeps its upper bound, as does one
    whose journal cannot be read; both are named through `say`. The result depends only on the
    two files, and the write replaces the exact version it read, so a repeat or a competing
    writer cannot make it count anything twice.
    """
    _require_lock(scratch, invocation)
    files = FileEvidence(scratch)
    found: dict[str, list[str]] = {"finalised": [], "left": [], "damaged": []}
    for run_id, where, raw in files.read_files():
        evidence = _provisional(raw)
        if evidence is None:
            continue
        found[_recover(files, run_id, evidence, Path(where), say)].append(where)
    return Recovered(tuple(found["finalised"]), tuple(found["left"]), tuple(found["damaged"]))


def final_record(provisional: Evidence, folded: Folded) -> Evidence:
    """The record of a killed attempt: what its journal settled, and the rest held."""
    return provisional.model_copy(
        update={
            "detail": RECOVERED_DETAIL,
            "drained": folded.unresolved == 0,
            "requests": folded.requests,
            "unresolved": folded.unresolved,
            "ledger_nanos": folded.settled_nanos,
            "ledger_usd": format_usd(from_nanos(folded.settled_nanos)),
            "held_nanos": folded.held_nanos,
            "held_usd": format_usd(from_nanos(folded.held_nanos)),
        }
    )


def _recover(
    files: FileEvidence, run_id: str, evidence: Evidence, where: Path, say: Callable[[str], None]
) -> str:
    task, attempt = evidence.task_id, evidence.attempt_id
    if evidence.run_id != run_id:
        return "left"
    journal = journal_beside(where.with_suffix(""))
    if not os.path.lexists(journal):
        say(f"{where} has no request journal, so its whole limit stays counted")
        return "left"
    try:
        size = journal.stat().st_size
    except OSError:
        size = 0
    if size > JOURNAL_CAP:
        say(f"{journal} is over {JOURNAL_CAP} bytes, so the whole limit in {where} stays counted")
        return "damaged"
    raw = read_bytes(journal, JOURNAL_CAP)
    if raw is None:
        say(f"{journal} cannot be read, so the whole limit in {where} stays counted")
        return "damaged"
    folded = fold(raw.splitlines(keepends=True))
    mine = folded is not None and folded.scope == attempt_scope(run_id, task, attempt)
    if folded is None or not mine or folded.limit != evidence.held_nanos:
        say(
            f"{journal} is damaged or is not this attempt's, so the whole limit in {where} stays counted"
        )
        return "damaged"
    try:
        stored = files.read_one(run_id, task, attempt)
        if stored is None or stored.body is None or _provisional(stored.body) != evidence:
            say(f"{where} changed while recovering, so it was left for the next start")
            return "left"
        data = encode_evidence(final_record(evidence, folded))
        written = files.replace(run_id, task, attempt, data, stored.version)
    except (OSError, StoreError) as error:
        say(f"{where} could not be recovered: {error}")
        return "left"
    if not written:
        say(f"{where} changed while recovering, so it was left for the next start")
        return "left"
    say(
        f"recovered {where} from its request journal: {folded.requests} requests, "
        f"${format_usd(from_nanos(folded.settled_nanos))} settled and "
        f"${format_usd(from_nanos(folded.held_nanos))} held"
    )
    return "finalised"


def _provisional(raw: bytes | None) -> Evidence | None:
    """The evidence in `raw` if it names its own ids and is still the provisional record."""
    data = None if raw is None else parse(raw)
    if data is None:
        return None
    try:
        evidence = Evidence.model_validate(data)
    except ValidationError:
        return None
    if evidence.detail != PROVISIONAL_DETAIL:
        return None
    return evidence if names(data, evidence.run_id, evidence.task_id, evidence.attempt_id) else None


def _require_lock(scratch: Scratch, invocation: Invocation) -> None:
    """Refuse unless `invocation` is this root's live lock and the lock file really is held."""
    if not invocation.held or invocation.root != scratch.root:
        raise LockNotHeldError(f"the worker lock of {scratch.root} is not held by this invocation")
    with scratch.worker_lock().open("ab") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        fcntl.flock(probe, fcntl.LOCK_UN)
    raise LockNotHeldError(f"nothing holds the worker lock of {scratch.root}")

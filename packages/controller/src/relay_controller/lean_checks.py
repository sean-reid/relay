"""Run each proof's Lean checks as one verification and give each declared check its own record."""

import contextlib
import dataclasses
import hashlib
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from relay_controller.check_result import Executed, blamed
from relay_controller.checks import CheckRunner, _sha256, run_checks
from relay_controller.crashes import DiskFullError
from relay_controller.held_out import HeldOutFiles
from relay_controller.lean_cache import WARM_SECONDS
from relay_controller.lean_container import Decide
from relay_controller.lean_reuse import Reuse
from relay_controller.lean_steps import Plan, groups, shared_steps
from relay_domain.acceptance import LEAN_ADAPTERS, CheckDefinition, CheckOutcome
from relay_domain.lean_imports import (
    MAX_UPSTREAM_FILE_BYTES,
    MAX_UPSTREAM_TOTAL_BYTES,
    held_landing,
)
from relay_domain.tasks import CheckRecord


@runtime_checkable
class LeanRunner(Protocol):
    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Decide | None = None,
    ) -> dict[str, Executed]:
        """Verify the proof in `tree` against the file `trusted`, once for all `definitions`,
        unless `reuse` says the results of an earlier run stand."""
        ...


@runtime_checkable
class LeanWarmer(Protocol):
    def warm(self, plan: Plan, left: Callable[[], float]) -> int:
        """Compile and keep the project modules of `plan` that are not kept yet, within the
        seconds `left` gives."""
        ...


def _pinned(
    challenge: CheckDefinition,
    held_out: HeldOutFiles | None,
    landing: str,
    sha256: str | None,
    limit: int | None = None,
) -> tuple[Path, int] | None:
    """The held-out file at `landing` and its size, if it has the hash and is within `limit`."""
    source = (held_out or {}).get(challenge.id, {}).get(landing)
    if source is None:
        return None
    with contextlib.suppress(OSError):
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() == sha256 and (limit is None or len(data) <= limit):
            return source, len(data)
    return None


def trusted_file(challenge: CheckDefinition, held_out: HeldOutFiles | None) -> Path | None:
    """The challenge's trusted file as the bundle gave it, if it still has the pinned hash."""
    found = _pinned(challenge, held_out, challenge.target or "", challenge.target_sha256)
    return found[0] if found else None


def trusted_upstream(
    challenge: CheckDefinition, held_out: HeldOutFiles | None
) -> tuple[Path, ...] | None:
    """The trusted copy of each upstream file of the challenge, in the order of its list, if
    every one still has the pinned hash and the copies are within the size limits."""
    found: list[Path] = []
    total = 0
    for item in challenge.upstream:
        pinned = _pinned(
            challenge, held_out, held_landing(item.module), item.sha256, MAX_UPSTREAM_FILE_BYTES
        )
        if pinned is None:
            return None
        found.append(pinned[0])
        total += pinned[1]
    return tuple(found) if total <= MAX_UPSTREAM_TOTAL_BYTES else None


def _record(
    definition: CheckDefinition,
    commit: str,
    executed: Executed,
    run_directory: Path,
    relative: str,
) -> CheckRecord:
    outcome, status, detail = executed[:3]
    blame = blamed(definition.id, definition.timeout_seconds, executed, False, True)
    if blame is not None:
        outcome, detail = CheckOutcome.FAILED, blame
    log = run_directory / relative
    return CheckRecord(
        check_id=definition.id,
        version=definition.version,
        adapter=definition.adapter,
        outcome=outcome,
        commit=commit,
        exit_status=status,
        detail=detail,
        output=relative if log.exists() and not executed.reused else None,
        output_sha256=_sha256(log) if log.exists() and not executed.reused else None,
        input_digest=executed.digest,
    )


def run_lean_checks(
    definitions: Sequence[CheckDefinition],
    tree: Path,
    commit: str,
    run_directory: Path,
    evidence: str,
    runner: LeanRunner,
    held_out: HeldOutFiles | None,
    owners: Mapping[str, str] | None = None,
    reuse: Reuse | None = None,
) -> list[CheckRecord]:
    """Verify each proof among `definitions` on its own and give every check its record."""
    relatives = {item.id: f"{evidence}/{item.id}.log" for item in definitions}
    logs = {check_id: run_directory / relative for check_id, relative in relatives.items()}
    for log in logs.values():
        log.parent.mkdir(parents=True, exist_ok=True)
    found: dict[str, Executed] = {}
    for group in groups(definitions, owners):
        steps = shared_steps(group)
        trusted = None if steps is None else trusted_file(steps.challenge, held_out)
        upstream = None if steps is None else trusted_upstream(steps.challenge, held_out)
        if steps is None or trusted is None or upstream is None:
            unavailable = Executed(
                CheckOutcome.ENVIRONMENT_ERROR, None, "the trusted file was not available"
            )
            found |= dict.fromkeys((item.id for item in group), unavailable)
        else:
            plan = dataclasses.replace(steps, trusted_upstream=upstream)
            files = {i.id: logs[i.id] for i in group}
            ran = (
                runner.lean(plan, group, tree, trusted, files)
                if reuse is None
                else runner.lean(plan, group, tree, trusted, files, reuse.for_group(group))
            )
            for check_id, done in ran.items():
                if done.reused:
                    logs[check_id].unlink(missing_ok=True)
            found |= ran
    return [
        _record(
            item,
            commit,
            found[item.id],
            run_directory,
            relatives[item.id],
        )
        for item in definitions
    ]


def run_all_checks(
    definitions: Sequence[CheckDefinition],
    tree: Path,
    commit: str,
    run_directory: Path,
    evidence: str,
    runner: CheckRunner,
    held_out: HeldOutFiles | None = None,
    candidate_programs: frozenset[str] = frozenset(),
    owners: Mapping[str, str] | None = None,
    candidate_setups: frozenset[str] = frozenset(),
    reuse: Reuse | None = None,
    touched: tuple[str, ...] | None = None,
    base_tree: Path | None = None,
) -> tuple[CheckRecord, ...]:
    """`run_checks`, with each proof's Lean checks run together when the runner can verify
    proofs. `owners` names the task of each check id when several tasks are checked at once;
    `reuse` says which Lean passes of earlier attempts may stand in place of a run."""
    lean = [item for item in definitions if item.adapter in LEAN_ADAPTERS]
    if not lean or not isinstance(runner, LeanRunner):
        return run_checks(
            definitions,
            tree,
            commit,
            run_directory,
            evidence,
            runner,
            held_out,
            candidate_programs,
            candidate_setups,
            touched,
            base_tree,
        )
    others = run_checks(
        [item for item in definitions if item.adapter not in LEAN_ADAPTERS],
        tree,
        commit,
        run_directory,
        evidence,
        runner,
        held_out,
        candidate_programs,
        candidate_setups,
        touched,
        base_tree,
    )
    proofs = run_lean_checks(
        lean, tree, commit, run_directory, evidence, runner, held_out, owners, reuse
    )
    by_id = {record.check_id: record for record in (*others, *proofs)}
    return tuple(by_id[item.id] for item in definitions)


def warm_lean(
    definitions: Sequence[CheckDefinition],
    runner: object,
    held_out: HeldOutFiles | None,
    owners: Mapping[str, str] | None = None,
    stop: Callable[[], bool] = lambda: False,
) -> int:
    """Have `runner` compile the project modules the proofs of `definitions` import, the longest
    chain first so the shorter ones find theirs kept, for WARM_SECONDS at most. `stop` is asked
    before each plan and each module. Returns
    how many modules were kept. Nothing that goes wrong here reaches the run, except a full
    disk, which the caller's disk handling must see."""
    if not isinstance(runner, LeanWarmer):
        return 0
    kept = 0
    try:
        plans: list[Plan] = []
        for group in groups(definitions, owners):
            steps = shared_steps(group)
            upstream = None if steps is None else trusted_upstream(steps.challenge, held_out)
            if steps is not None and upstream:
                plans.append(dataclasses.replace(steps, trusted_upstream=upstream))
        plans.sort(key=lambda plan: -len(plan.trusted_upstream))
        until = time.monotonic() + WARM_SECONDS

        def left() -> float:
            return 0.0 if stop() else max(until - time.monotonic(), 0.0)

        for plan in plans:
            if stop():
                break
            kept += runner.warm(plan, left)
    except DiskFullError:
        raise
    except Exception:
        logging.getLogger("relay.lean-cache").warning("the warm step failed", exc_info=True)
    return kept

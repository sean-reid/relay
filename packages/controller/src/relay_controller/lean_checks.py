"""Run each proof's Lean checks as one verification and give each declared check its own record."""

import contextlib
import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from relay_controller.check_result import Executed, blamed
from relay_controller.checks import CheckRunner, _sha256, run_checks
from relay_controller.held_out import HeldOutFiles
from relay_controller.lean_steps import Plan, groups, shared_steps
from relay_domain.acceptance import LEAN_ADAPTERS, CheckDefinition, CheckOutcome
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
    ) -> dict[str, Executed]:
        """Verify the proof in `tree` against the file `trusted`, once for all `definitions`."""
        ...


def trusted_file(challenge: CheckDefinition, held_out: HeldOutFiles | None) -> Path | None:
    """The challenge's trusted file as the bundle gave it, if it still has the pinned hash."""
    source = (held_out or {}).get(challenge.id, {}).get(challenge.target or "")
    if source is None:
        return None
    with contextlib.suppress(OSError):
        if hashlib.sha256(source.read_bytes()).hexdigest() == challenge.target_sha256:
            return source
    return None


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
        output=relative if log.exists() else None,
        output_sha256=_sha256(log) if log.exists() else None,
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
        if steps is None or trusted is None:
            unavailable = Executed(
                CheckOutcome.ENVIRONMENT_ERROR, None, "the trusted file was not available"
            )
            found |= dict.fromkeys((item.id for item in group), unavailable)
        else:
            found |= runner.lean(steps, group, tree, trusted, {i.id: logs[i.id] for i in group})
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
) -> tuple[CheckRecord, ...]:
    """`run_checks`, with each proof's Lean checks run together when the runner can verify
    proofs. `owners` names the task of each check id when several tasks are checked at once."""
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
    )
    proofs = run_lean_checks(lean, tree, commit, run_directory, evidence, runner, held_out, owners)
    by_id = {record.check_id: record for record in (*others, *proofs)}
    return tuple(by_id[item.id] for item in definitions)

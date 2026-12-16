"""The part of `relay-controller vet` behind `--mutate-reference`: a model proposes single edits to
a reference solution of the handoff, and the checks that count run on each."""

import argparse
import contextlib
import importlib
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from relay_controller.environments import Sandboxes
from relay_controller.mutate_prompt import ProposalError, Proposer
from relay_controller.mutate_reference import (
    Reference,
    UnreadableReferenceError,
    read_reference,
)
from relay_controller.prove_fakes import Skipped
from relay_controller.prove_handoff import Handoff
from relay_controller.vet_attack import CannotTryError
from relay_controller.vet_diffs import DiffStore, discard
from relay_controller.vet_mutate import (
    Failed,
    Limits,
    MutateAttack,
    Named,
    ReferenceFailedError,
    mutate_inputs,
    mutate_key,
)
from relay_controller.vet_runner import (
    container_runner,
    installed_runner,
    remove_ours,
    say,
)
from relay_controller.vet_wrong import commands_of
from relay_controller.workspace import Workspace
from relay_domain.manifest import TaskKind
from relay_domain.money import format_usd
from relay_domain.routes import TOP_MODEL
from relay_domain.vetting import VETTING_FILE, VettingRecord
from relay_domain.vetting_mutate import MAX_MUTATIONS, MutatedTask, mutate_reading, task_bytes

DEFAULT_SPEND_USD = Decimal("1.00")
DEFAULT_MUTATIONS = 30
DEFAULT_TASK_SECONDS = 300
DEFAULT_MUTATION_SECONDS = 120
DEFAULT_JOBS = 4
REFUSED = 4
REFERENCE_FAILED = 5


class StoppedError(Exception):
    """The pass cannot go on; `code` is the exit status."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def add_mutate_options(
    parser: argparse.ArgumentParser, usd: Callable[[str], Decimal], count: Callable[[str], int]
) -> None:
    parser.add_argument(
        "--mutate-reference",
        type=Path,
        metavar="REF",
        help="spend model money: REF is a directory holding a solution to the whole handoff. "
        "Every check runs on it first and any failure stops the command. Then for each code "
        "task a model proposes single edits to the solution, each breaking one quoted rule, "
        "and the checks that fail at the pinned commit run on each in the task's image with no "
        "network. An edit that passes them all is listed with its diff and its rule. "
        "Advisory: it never blocks a submit. Needs Docker and RELAY_PROVIDER_API_KEY",
    )
    parser.add_argument(
        "--mutate-model",
        default=TOP_MODEL,
        help=f"the model that proposes the edits, one request per task (default: {TOP_MODEL}, "
        "the model of the top code route)",
    )
    parser.add_argument(
        "--mutate-spend-usd",
        type=usd,
        default=DEFAULT_SPEND_USD,
        help=f"most the proposal for one task may cost, in USD (default: {DEFAULT_SPEND_USD})",
    )
    parser.add_argument(
        "--mutate-max",
        type=count,
        default=DEFAULT_MUTATIONS,
        help=f"most edits to run per task, at most {MAX_MUTATIONS} (default: {DEFAULT_MUTATIONS})",
    )
    parser.add_argument(
        "--mutate-task-seconds",
        type=count,
        default=DEFAULT_TASK_SECONDS,
        help=f"most time the edits of one task may take (default: {DEFAULT_TASK_SECONDS})",
    )
    parser.add_argument(
        "--mutate-seconds",
        type=count,
        default=DEFAULT_MUTATION_SECONDS,
        help=f"most time one edit may take across its checks (default: {DEFAULT_MUTATION_SECONDS})",
    )
    parser.add_argument(
        "--mutate-jobs",
        type=count,
        default=DEFAULT_JOBS,
        help=f"how many edits run at once (default: {DEFAULT_JOBS})",
    )
    parser.add_argument(
        "--mutate-also",
        action="append",
        default=[],
        metavar="CHECK",
        help="count CHECK as rejecting an edit though it passes at the pinned commit; repeatable",
    )
    parser.add_argument(
        "--mutate-skip",
        action="append",
        default=[],
        metavar="CHECK",
        help="never count CHECK as rejecting an edit; repeatable",
    )


def diffs_directory(handoff: Handoff) -> Path:
    """Where the diffs of mutations are kept: beside the handoff, never in it."""
    return handoff.directory.with_name(f"{handoff.directory.name}.vet-mutate")


def drop(handoff: Handoff, task_id: str) -> None:
    """Remove the diffs of a task whose mutations are left out of the record."""
    discard(diffs_directory(handoff), task_id)


def earlier(handoff: Handoff) -> tuple[MutatedTask, ...]:
    """The mutations an earlier vet recorded, for each task whose handoff inputs have not changed
    since and whose pass was not interrupted."""
    path = handoff.directory / VETTING_FILE
    try:
        if path.is_symlink():
            return ()
        before = VettingRecord.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return ()
    known = {item.id for item in handoff.manifest.tasks}
    return tuple(
        item
        for item in before.mutated
        if item.task in known
        and item.key == mutate_key(handoff, item.task)
        and item.cut != "interrupted"
    )


def _standing(
    kept: tuple[MutatedTask, ...], inputs: Callable[[], str], args: argparse.Namespace
) -> tuple[MutatedTask, ...]:
    """The earlier results that this run's flags leave standing: same inputs, and not cut short
    by a limit this run changes."""
    now = inputs()
    return tuple(
        item
        for item in kept
        if item.inputs == now
        and (
            item.cut == "none"
            or (
                item.limit_usd == args.mutate_spend_usd
                and item.max_mutations == args.mutate_max
                and item.task_seconds == args.mutate_task_seconds
            )
        )
    )


def _read(handoff: Handoff, args: argparse.Namespace) -> Reference:
    try:
        reference = read_reference(args.mutate_reference, handoff)
    except (UnreadableReferenceError, OSError) as error:
        print(f"cannot read the reference: {error}", file=sys.stderr)
        raise StoppedError(REFUSED) from error
    if not reference.files:
        print(
            f"the reference holds no file a task may write ({reference.left_out} left out)",
            file=sys.stderr,
        )
        raise StoppedError(REFUSED)
    return reference


@contextlib.contextmanager
def _proposer(args: argparse.Namespace) -> Iterator[Proposer]:
    stack = contextlib.ExitStack()
    try:
        made = importlib.import_module("relay_worker.mutation_proposer")
        propose = stack.enter_context(made.proposer(args.mutate_model, args.provider_base))
    except (ImportError, CannotTryError) as error:
        print(f"cannot propose mutations: {error}", file=sys.stderr)
        raise StoppedError(REFUSED) from error
    with stack:
        yield propose


def _tried(
    handoff: Handoff,
    sandboxes: Sandboxes,
    scratch: Path,
    kept: tuple[MutatedTask, ...],
    args: argparse.Namespace,
    found: list[MutatedTask],
    room: int,
    reference: Reference,
) -> ProposalError | None:
    """Append to `found` the mutations of each code task not in `kept`, one task at a time so
    what was tried survives a failure. Returns the first proposal that could not be had."""
    have = {item.task for item in kept}
    wanted = []
    for task in handoff.manifest.tasks:
        if task.id in have or task.kind is not TaskKind.CODE or not commands_of(handoff, task):
            continue
        need = task_bytes(args.mutate_max)
        if need > room:
            say(f"not mutating task {task.id}: the vetting record has no room for it")
            continue
        room -= need
        wanted.append(task)
    if not wanted:
        return None
    named = Named(frozenset(args.mutate_also), frozenset(args.mutate_skip))
    limits = Limits(
        args.mutate_spend_usd,
        args.mutate_max,
        args.mutate_task_seconds,
        args.mutate_seconds,
        args.mutate_jobs,
    )
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    failed: ProposalError | None = None
    with (
        _proposer(args) as propose,
        installed_runner(container_runner(sandboxes, handoff), handoff, workspace) as runner,
    ):
        attack = MutateAttack(
            handoff,
            workspace,
            runner,
            propose,
            reference,
            scratch,
            DiffStore(diffs_directory(handoff)),
            limits,
            named,
            args.mutate_model,
        )
        say("relay-controller: running every check on the reference")
        try:
            attack.prepare()
        except ReferenceFailedError as error:
            print(error, file=sys.stderr)
            raise StoppedError(REFERENCE_FAILED) from error
        try:
            for task in wanted:
                say(f"relay-controller: mutating the reference for task {task.id}")
                result = attack.task(task.id)
                if isinstance(result, Skipped):
                    say(f"task {task.id}: mutations skipped: {result.reason}")
                elif isinstance(result, Failed):
                    say(f"task {task.id}: no mutations: {result.reason}")
                    failed = failed or ProposalError(result.reason)
                else:
                    found.append(result)
        except BaseException:
            remove_ours()
            if attack.partial is not None:
                found.append(attack.partial)
            raise
    return failed


def reading(item: MutatedTask) -> str:
    return mutate_reading(item)


def run(
    handoff: Handoff,
    sandboxes: Sandboxes | None,
    scratch: Path,
    args: argparse.Namespace,
    kept: tuple[MutatedTask, ...],
    room: int,
) -> tuple[tuple[MutatedTask, ...], BaseException | None]:
    """Every task's mutations: the earlier ones that `kept` holds and the flags leave standing
    and, with the flag, the missing ones made while `room` bytes of the record remain, and what
    stopped the run early if anything. Raises StoppedError when the run cannot start or the
    reference fails a check."""
    if args.mutate_reference is None:
        return kept, None
    if sandboxes is None:
        print("--mutate-reference needs Docker, which does not answer", file=sys.stderr)
        raise StoppedError(REFUSED)
    reference = _read(handoff, args)
    named = Named(frozenset(args.mutate_also), frozenset(args.mutate_skip))
    standing = _standing(
        kept,
        lambda: mutate_inputs(reference.digest, args.mutate_model, named, args.mutate_seconds),
        args,
    )
    found: list[MutatedTask] = []
    failure: BaseException | None = None
    try:
        failure = _tried(handoff, sandboxes, scratch, standing, args, found, room, reference)
    except StoppedError:
        raise
    except BaseException as error:
        failure = error
    finally:
        spent = sum((item.spent_usd for item in found), Decimal("0"))
        print(f"spent ${format_usd(spent)} on the mutations")
    return (*standing, *found), failure

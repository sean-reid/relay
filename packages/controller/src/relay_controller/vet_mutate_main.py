"""The part of `relay-controller vet` behind `--mutate-reference`: a model proposes single edits to
a reference solution of the handoff, and the checks that count run on each."""

import argparse
import contextlib
import importlib
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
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
from relay_controller.prove_handoff import Handoff
from relay_controller.vet_attack import CannotTryError
from relay_controller.vet_diffs import DiffStore, discard, flat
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
from relay_domain.manifest import Task, TaskKind
from relay_domain.money import format_usd
from relay_domain.routes import TOP_MODEL
from relay_domain.vetting import VETTING_FILE, VettingRecord
from relay_domain.vetting_mutate import (
    MAX_MUTATIONS,
    MutatedTask,
    Omitted,
    mutate_reading,
    task_bytes,
)

DEFAULT_SPEND_USD = Decimal("1.00")
DEFAULT_MUTATIONS = 30
DEFAULT_TASK_SECONDS = 300
DEFAULT_MUTATION_SECONDS = 120
DEFAULT_JOBS = 4
BROKE = 3
REFUSED = 4
REFERENCE_FAILED = 5


class StoppedError(Exception):
    """The pass cannot go on; `code` is the exit status."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _mutations(text: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= MAX_MUTATIONS:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a whole number from 1 to {MAX_MUTATIONS}"
        )
    return int(text)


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
        type=_mutations,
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


def earlier(handoff: Handoff) -> tuple[tuple[MutatedTask, ...], tuple[Omitted, ...]]:
    """The mutations an earlier vet recorded, for each task whose handoff inputs have not changed
    since, whose pass was not interrupted and whose reference, when it is still where it was,
    holds what it held; and the tasks it left out."""
    path = handoff.directory / VETTING_FILE
    try:
        if path.is_symlink():
            return (), ()
        before = VettingRecord.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return (), ()
    known = {item.id for item in handoff.manifest.tasks}
    seen: dict[str, str | None] = {}

    def holds(item: MutatedTask) -> bool:
        if item.reference not in seen:
            try:
                seen[item.reference] = read_reference(Path(item.reference), handoff).digest
            except (UnreadableReferenceError, OSError):
                seen[item.reference] = None
        return seen[item.reference] in (None, item.reference_sha256)

    kept = tuple(
        item
        for item in before.mutated
        if item.task in known
        and item.reference
        and item.key == mutate_key(handoff, item.task)
        and item.cut != "interrupted"
        and holds(item)
    )
    have = {item.task for item in kept}
    return kept, tuple(item for item in before.omitted if item.task in known - have)


def _standing(
    kept: tuple[MutatedTask, ...], inputs: str, args: argparse.Namespace
) -> tuple[MutatedTask, ...]:
    """The earlier results that this run's flags leave standing: same inputs and the same
    mutation limit, and not cut short by a limit this run changes."""
    return tuple(
        item
        for item in kept
        if item.inputs == inputs
        and item.max_mutations == args.mutate_max
        and (
            item.cut == "none"
            or (
                item.limit_usd == args.mutate_spend_usd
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


@dataclass
class Result:
    """The mutations and left-out tasks to record, and what stopped the pass early if anything."""

    mutated: tuple[MutatedTask, ...]
    omitted: tuple[Omitted, ...]
    failure: BaseException | None = None


class Mutating:
    """A pass over the tasks that the flags and the earlier record leave to do. It is made after
    the reference has been read and has passed every check, so what it costs is known to buy
    something."""

    def __init__(
        self,
        standing: tuple[MutatedTask, ...],
        omitted: tuple[Omitted, ...],
        attack: MutateAttack | None = None,
        wanted: Sequence[Task] = (),
    ) -> None:
        self._standing = standing
        self._omitted = omitted
        self._attack = attack
        self._wanted = wanted

    def skip(self, why: str) -> Result:
        """The earlier results, with each task still to do left out for `why`."""
        left = {item.task: item for item in self._omitted}
        left.update({item.id: Omitted(task=item.id, reason=why) for item in self._wanted})
        return Result(self._standing, tuple(left.values()))

    def run(self, room: int, max_mutations: int) -> Result:
        """Mutate each task still to do while `room` bytes of the record remain."""
        if self._attack is None:
            return Result(self._standing, self._omitted)
        found: list[MutatedTask] = []
        left: list[Omitted] = []
        failure: BaseException | None = None
        try:
            for task in self._wanted:
                if room < task_bytes(max_mutations):
                    left.append(Omitted(task=task.id, reason="the vetting record has no room"))
                    continue
                say(f"relay-controller: mutating the reference for task {task.id}")
                result = self._attack.task(task.id)
                if isinstance(result, MutatedTask):
                    found.append(result)
                    room -= len(result.model_dump_json(indent=2))
                    continue
                left.append(Omitted(task=task.id, reason=flat(result.reason, 250)))
                if isinstance(result, Failed):
                    failure = failure or ProposalError(result.reason)
        except BaseException as error:
            remove_ours()
            if self._attack.partial is not None:
                found.append(self._attack.partial)
            failure = error
        finally:
            spent = sum((item.spent_usd for item in found), Decimal("0"))
            print(f"spent ${format_usd(spent)} on the mutations")
        for item in left:
            say(f"task {item.task}: mutations left out: {item.reason}")
        return Result((*self._standing, *found), tuple(left), failure)


@contextlib.contextmanager
def mutating(
    handoff: Handoff,
    sandboxes: Sandboxes | None,
    scratch: Path,
    args: argparse.Namespace,
    kept: tuple[MutatedTask, ...],
    omitted: tuple[Omitted, ...],
) -> Iterator[Mutating]:
    """Get ready to mutate: read the reference, work out what earlier results stand, and when a
    task is left to do, bring up the model and the runner and run every check on the reference.
    Raises StoppedError when the pass cannot start or the reference fails a check, before
    anything else of the vet has spent money."""
    if args.mutate_reference is None:
        yield Mutating(kept, omitted)
        return
    if sandboxes is None:
        print("--mutate-reference needs Docker, which does not answer", file=sys.stderr)
        raise StoppedError(REFUSED)
    reference = _read(handoff, args)
    named = Named(frozenset(args.mutate_also), frozenset(args.mutate_skip))
    standing = _standing(
        kept,
        mutate_inputs(handoff, reference.digest, args.mutate_model, named, args.mutate_seconds),
        args,
    )
    have = {item.task for item in standing}
    wanted = [
        task
        for task in handoff.manifest.tasks
        if task.id not in have and task.kind is TaskKind.CODE and commands_of(handoff, task)
    ]
    if not wanted:
        yield Mutating(standing, ())
        return
    limits = Limits(
        args.mutate_spend_usd,
        args.mutate_max,
        args.mutate_task_seconds,
        args.mutate_seconds,
        args.mutate_jobs,
    )
    stack = contextlib.ExitStack()
    try:
        workspace = Workspace(scratch / "work", datetime.now(UTC))
        workspace.import_bundle(handoff.bundle, handoff.commit)
        propose = stack.enter_context(_proposer(args))
        runner = stack.enter_context(
            installed_runner(container_runner(sandboxes, handoff), handoff, workspace)
        )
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
        attack.prepare()
    except BaseException as error:
        remove_ours()
        stack.close()
        if isinstance(error, ReferenceFailedError):
            print(error, file=sys.stderr)
            raise StoppedError(REFERENCE_FAILED) from error
        if isinstance(error, Exception) and not isinstance(error, StoppedError):
            print(f"cannot prepare the mutations: {type(error).__name__}: {error}", file=sys.stderr)
            raise StoppedError(BROKE) from error
        raise
    with stack:
        yield Mutating(standing, (), attack, wanted)


def reading(item: MutatedTask) -> str:
    return mutate_reading(item)

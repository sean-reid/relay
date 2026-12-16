"""The part of `relay-controller vet` behind `--wrong-implementations`: a cheap model writes
wrong implementations of each code task, and every check of the task runs on each."""

import argparse
import contextlib
import importlib
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps_source import CommitSource
from relay_controller.environments import Sandboxes
from relay_controller.prove_fakes import Skipped
from relay_controller.prove_handoff import Handoff
from relay_controller.prove_runner import cache_root, command_environments
from relay_controller.vet_attack import CannotTryError, Tried
from relay_controller.vet_diffs import DiffStore, discard
from relay_controller.vet_wrong import (
    DEFAULT_SPEND_USD,
    DEFAULT_TURNS,
    WrongAttack,
    commands_of,
    task_bytes,
    wrong_key,
)
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.money import format_usd
from relay_domain.vetting import VETTING_FILE, VettingRecord
from relay_domain.vetting_wrong import WrongTask

Attempter = Callable[[Assignment], Tried]


def add_wrong_options(
    parser: argparse.ArgumentParser, usd: Callable[[str], Decimal], count: Callable[[str], int]
) -> None:
    parser.add_argument(
        "--wrong-implementations",
        action="store_true",
        help="spend model money: for each code task, a cheap model writes a few plausible wrong "
        "implementations of the files the task may write, and every check of the task runs on "
        "each in the task's image with no network. A check that passes one that another check "
        "rejects reads WEAK. Needs Docker and RELAY_PROVIDER_API_KEY",
    )
    parser.add_argument(
        "--wrong-spend-usd",
        type=usd,
        default=DEFAULT_SPEND_USD,
        help=f"most the wrong implementations of one task may cost, in USD (default: "
        f"{DEFAULT_SPEND_USD})",
    )
    parser.add_argument(
        "--wrong-turns",
        type=count,
        default=DEFAULT_TURNS,
        help=f"most turns one wrong implementation may take (default: {DEFAULT_TURNS})",
    )


def diffs_directory(handoff: Handoff) -> Path:
    """Where the diffs of wrong implementations are kept: beside the handoff, never in it, so
    the bundle does not carry them."""
    return handoff.directory.with_name(f"{handoff.directory.name}.vet-wrong")


@contextlib.contextmanager
def attempting(
    handoff: Handoff,
    sandboxes: Sandboxes,
    commit: Callable[[Path, str], str],
    args: argparse.Namespace,
    tasks: int,
) -> Iterator[Attempter]:
    """The model side: one agent session per wrong implementation, behind the metering gateway."""
    attempts = importlib.import_module("relay_worker.statement_attempts")
    with attempts.attempter(
        commit,
        sandboxes,
        handoff.manifest.execution,
        spend_usd=args.wrong_spend_usd,
        turns=args.wrong_turns,
        attempts=max(tasks, 1),
        api_base=args.provider_base,
    ) as attempt:
        yield attempt


def container_runner(sandboxes: Sandboxes, handoff: Handoff) -> CheckRunner:
    """The runner the proof uses, over the images of the handoff's command checks."""
    sandboxes.ready(command_environments(handoff))
    return ContainerRunner(sandboxes)


def carried(handoff: Handoff, args: argparse.Namespace) -> tuple[WrongTask, ...]:
    """The wrong implementations an earlier vet recorded, for each task whose inputs have not
    changed since and whose run was not cut short by a cap this run changes, so a plain rerun
    does not discard money already spent."""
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
        for item in before.wrong
        if item.task in known
        and item.key == wrong_key(handoff, item.task)
        and item.stopped != "interrupted"
        and (item.stopped == "none" or item.limit_usd == args.wrong_spend_usd)
    )


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def tried(
    handoff: Handoff,
    sandboxes: Sandboxes,
    scratch: Path,
    kept: tuple[WrongTask, ...],
    args: argparse.Namespace,
    found: list[WrongTask],
    room: int,
) -> None:
    """Append to `found` the wrong implementations of each code task not in `kept`, one task at a
    time so what was tried survives a failure, then print what each task showed. Raises
    CannotTryError when the attempts cannot start."""
    have = {item.task for item in kept}
    wanted = []
    for item in handoff.manifest.tasks:
        commands = commands_of(handoff, item)
        if item.id in have or not commands:
            continue
        need = task_bytes(len(commands))
        if need > room:
            _say(f"not trying task {item.id}: the vetting record has no room for it")
            continue
        room -= need
        wanted.append(item)
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    runner = container_runner(sandboxes, handoff)
    prepare = getattr(runner, "prepare", None)
    installing = (
        contextlib.nullcontext({})
        if prepare is None
        else prepare(cache_root(), _say)(
            CommitSource(workspace, handoff.commit), command_environments(handoff)
        )
    )
    with (
        installing as installed,
        attempting(handoff, sandboxes, workspace.commit_all, args, len(wanted)) as attempt,
    ):
        bound = getattr(runner, "bound", None)
        attack = WrongAttack(
            handoff,
            workspace,
            bound(installed) if installed and bound else runner,
            attempt,
            scratch,
            DiffStore(diffs_directory(handoff)),
            args.wrong_spend_usd,
        )
        try:
            for task in wanted:
                _say(f"relay-controller: writing wrong implementations of task {task.id}")
                result = attack.task(task.id)
                if isinstance(result, Skipped):
                    _say(f"task {task.id}: wrong implementations skipped: {result.reason}")
                else:
                    found.append(result)
        finally:
            partial = attack.interrupted()
            if partial is not None:
                found.append(partial)


def drop(handoff: Handoff, task_id: str) -> None:
    """Remove the diffs of a task whose wrong implementations are left out of the record."""
    discard(diffs_directory(handoff), task_id)


def reading(item: WrongTask) -> str:
    made = [i for i in item.implementations if i.made]
    rejected = sum(i.verdict == "rejected" for i in made)
    line = f"{len(made)} wrong implementations made, {rejected} rejected by a check"
    if item.read:
        line += f", {len(item.read)} passed every check: read it"
    return line


def run(
    handoff: Handoff,
    sandboxes: Sandboxes | None,
    scratch: Path,
    args: argparse.Namespace,
    kept: tuple[WrongTask, ...],
    room: int,
) -> tuple[tuple[WrongTask, ...], BaseException | None] | None:
    """Every task's wrong implementations, the earlier ones `kept` and, with the flag, the missing
    ones written while `room` bytes of the record remain, and what stopped the run early if
    anything. None when the run cannot start."""
    if not args.wrong_implementations:
        return kept, None
    if sandboxes is None:
        print("--wrong-implementations needs Docker, which does not answer", file=sys.stderr)
        return None
    found: list[WrongTask] = []
    failure: BaseException | None = None
    try:
        tried(handoff, sandboxes, scratch, kept, args, found, room)
    except (ImportError, CannotTryError) as error:
        print(f"cannot write wrong implementations: {error}", file=sys.stderr)
        return None
    except BaseException as error:
        failure = error
    finally:
        spent = sum((item.spent_usd for item in found), Decimal("0"))
        print(f"spent ${format_usd(spent)} on the wrong implementations")
    return (*kept, *found), failure

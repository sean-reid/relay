"""`relay vet DIR`: trace each requirement of a handoff to the checks that cover it,
evaluate each proof statement on the instances its task lists, and with `--try-proofs` let a cheap
model try to prove each statement and its negation. With `--wrong-implementations`, a cheap model
writes wrong implementations of each code task for its checks to reject. With `--mutate-reference`,
a model proposes single edits to a reference solution, and the checks that count run on each."""

import argparse
import contextlib
import importlib
import sys
import tempfile
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from relay_controller.check_result import sandbox_failed_line
from relay_controller.container import RefusedError, SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.dockerio import available
from relay_controller.environments import Sandboxes, UnknownEnvironmentError, container_sandboxes
from relay_controller.lean_eval import Evaluation, evaluate
from relay_controller.lean_steps import Ended, Plan, Step
from relay_controller.prove_handoff import Handoff, NotReadyError, load_handoff
from relay_controller.sandbox_labels import sandbox_labels
from relay_controller.vet_attack import (
    DEFAULT_SPEND_USD,
    DEFAULT_TURNS,
    Attack,
    CannotTryError,
    statement_key,
)
from relay_controller.vet_lean import Run, statements
from relay_controller.vet_mutate_main import (
    Result,
    StoppedError,
    add_mutate_options,
    earlier,
    mutating,
)
from relay_controller.vet_mutate_main import reading as mutate_reading
from relay_controller.vet_wrong_main import add_wrong_options, carried, drop, reading
from relay_controller.vet_wrong_main import run as wrong_run
from relay_controller.workspace import Workspace
from relay_domain.commandline import relay_command
from relay_domain.money import format_usd
from relay_domain.vetting import (
    NOT_LISTED,
    VETTING_FILE,
    VETTING_MAX_BYTES,
    VettedStatement,
    VettingRecord,
    flags,
    vet,
)
from relay_domain.vetting_mutate import MutatedTask, Omitted, trimmed
from relay_domain.vetting_wrong import WrongTask
from relay_store.attachment import write_attachment

NOT_READY = 2
BROKE = 3
REFUSED = 4


def _usd(text: str) -> Decimal:
    try:
        amount = Decimal(text)
    except InvalidOperation:
        amount = Decimal(-1)
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -9:  # type: ignore[operator]
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive amount in USD")
    return amount


def _count(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive whole number")
    return int(text)


def add_vet_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("directory", type=Path, help="a handoff directory that prepare made ready")
    parser.add_argument(
        "--try-proofs",
        action="store_true",
        help="spend model money: for each Lean statement, a cheap model tries to prove it and to "
        "prove its negation, in the Lean image with no network. A proved negation means the "
        "statement is false as written; a quick proof of the statement means it may be trivial "
        "or vacuous. Needs Docker and RELAY_PROVIDER_API_KEY",
    )
    parser.add_argument(
        "--try-spend-usd",
        type=_usd,
        default=DEFAULT_SPEND_USD,
        help=f"most one attempt may spend, in USD (default: {DEFAULT_SPEND_USD})",
    )
    parser.add_argument(
        "--try-turns",
        type=_count,
        default=DEFAULT_TURNS,
        help=f"most turns one attempt may take (default: {DEFAULT_TURNS})",
    )
    parser.add_argument(
        "--provider-base",
        metavar="URL",
        help="send the attempts' requests here instead of the provider's API, and the provider "
        "key with them, so only https or http to this machine is accepted; for tests",
    )
    add_wrong_options(parser, _usd, _count)
    add_mutate_options(parser, _usd, _count)


def _evaluator(sandboxes: Sandboxes) -> Run:
    """The way to evaluate a statement in the Lean image."""

    def run(plan: Plan, text: str) -> Evaluation:
        try:
            return evaluate(sandboxes.get(plan.environment), plan, text)
        except RefusedError as error:
            return Evaluation(Step(Ended.FAILED, None, str(error)), "")
        except (SandboxError, UnknownEnvironmentError, ValueError, OSError) as error:
            return Evaluation(Step(Ended.BROKEN, None, sandbox_failed_line(error)), "")

    return run


def _tried(
    handoff: Handoff,
    sandboxes: Sandboxes,
    run: Run,
    scratch: Path,
    kept: tuple[VettedStatement, ...],
    args: argparse.Namespace,
    found: list[VettedStatement],
) -> None:
    """Append to `found` each statement of `kept` with what a cheap model made of it and of its
    negation, one at a time, so what was tried survives a failure. Raises CannotTryError when the
    attempts cannot start."""
    attempts = importlib.import_module("relay_worker.statement_attempts")
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    workspace.import_bundle(handoff.bundle, handoff.commit)
    with attempts.attempter(
        workspace.commit_all,
        sandboxes,
        handoff.manifest.execution,
        spend_usd=args.try_spend_usd,
        turns=args.try_turns,
        attempts=2 * max(len(kept), 1),
        api_base=args.provider_base,
    ) as attempt:
        try:
            sandboxes.ready(
                {t.environment for t in handoff.manifest.tasks if t.id in {i.task for i in kept}}
            )
        except (SandboxError, UnknownEnvironmentError, OSError) as error:
            raise CannotTryError(sandbox_failed_line(error)) from error
        attack = Attack(
            handoff,
            workspace,
            ContainerRunner(sandboxes),
            attempt,
            run,
            scratch,
            args.try_spend_usd,
        )
        for item in kept:
            print(f"relay: trying task {item.task}", file=sys.stderr, flush=True)
            try:
                found.append(item.model_copy(update={"attack": attack.statement(item.task)}))
            except BaseException:
                if attack.partial is not None:
                    found.append(item.model_copy(update={"attack": attack.partial}))
                raise


def _carried(handoff: Handoff, kept: tuple[VettedStatement, ...]) -> tuple[VettedStatement, ...]:
    """`kept` with the proof attempts an earlier vet recorded, for each statement that has not
    changed since, so a plain rerun does not discard money already spent."""
    path = handoff.directory / VETTING_FILE
    try:
        if path.is_symlink():
            return kept
        before = VettingRecord.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return kept
    old = {i.task: i.attack for i in before.statements if i.attack and i.attack.statement_key}
    found = []
    for item in kept:
        earlier = old.get(item.task)
        if earlier and earlier.statement_key == statement_key(handoff, item.task):
            item = item.model_copy(update={"attack": earlier})
        found.append(item)
    return tuple(found)


def _reading(item: VettedStatement) -> str:
    attack = item.attack
    if attack is None:
        return ""
    if attack.reading == "negation_proved":
        return "negation proved, the statement is false as written"
    if attack.reading == "proved":
        return f"proved in {attack.proof.turns} turns, likely trivial or vacuous"
    return "neither proved" if attack.reading == "neither" else "not tried"


def vet_command(args: argparse.Namespace) -> int:
    try:
        handoff = load_handoff(args.directory, (VETTING_FILE,))
    except NotReadyError as error:
        print(f"not a ready handoff: {error}", file=sys.stderr)
        return NOT_READY
    with (
        tempfile.TemporaryDirectory(prefix="relay-vet-") as scratch,
        contextlib.ExitStack() as stack,
    ):
        listed = any(check.instances for check in handoff.acceptance.checks)
        sandboxes = None
        if (
            listed or args.try_proofs or args.wrong_implementations or args.mutate_reference
        ) and available():
            sandboxes = container_sandboxes(sandbox_labels(Path(scratch)))
        kept_mutated, kept_omitted = earlier(handoff)
        try:
            mutation = stack.enter_context(
                mutating(handoff, sandboxes, Path(scratch), args, kept_mutated, kept_omitted)
            )
        except StoppedError as stopped:
            return stopped.code
        run = _evaluator(sandboxes) if sandboxes is not None and listed else None
        kept = _carried(handoff, statements(handoff, run))
        tried: list[VettedStatement] = []
        failure: BaseException | None = None
        if args.try_proofs and kept:
            if sandboxes is None:
                print("--try-proofs needs Docker, which does not answer", file=sys.stderr)
                return REFUSED
            try:
                _tried(handoff, sandboxes, _evaluator(sandboxes), Path(scratch), kept, args, tried)
            except (ImportError, CannotTryError) as error:
                print(f"cannot try the proofs: {error}", file=sys.stderr)
                return REFUSED
            except BaseException as error:
                failure = error
            finally:
                spent = sum((i.attack.spent_usd for i in tried if i.attack), Decimal("0"))
                print(f"spent ${format_usd(spent)} on the proof attempts")
            kept = (*tried, *kept[len(tried) :])
        elif args.try_proofs:
            print("no Lean statements to try")
        kept_wrong = carried(handoff, args)

        def sized(wrong: tuple[WrongTask, ...], mutated: tuple[MutatedTask, ...]) -> int:
            base = vet(
                handoff.manifest,
                handoff.acceptance,
                handoff.acceptance_sha256,
                kept,
                wrong,
                mutated,
            )
            return VETTING_MAX_BYTES - len(base.model_dump_json(indent=2))

        wrong = kept_wrong
        result: Result | None = None
        why = "the proof attempts stopped early"
        if failure is not None and args.wrong_implementations:
            print(f"--wrong-implementations was skipped: {why}", file=sys.stderr)
        if failure is None:
            wrote = wrong_run(
                handoff, sandboxes, Path(scratch), args, kept_wrong, sized(kept_wrong, kept_mutated)
            )
            if wrote is None:
                return REFUSED
            wrong, failure = wrote
            if failure is None:
                result = mutation.run(sized(wrong, kept_mutated), args.mutate_max)
                failure = result.failure
            else:
                why = "the wrong-implementation pass stopped early"
        if failure is not None and result is None:
            result = mutation.skip(why)
            if args.mutate_reference:
                print(f"--mutate-reference was skipped: {why}", file=sys.stderr)
    mutated, omitted = (result.mutated, result.omitted) if result else (kept_mutated, kept_omitted)
    record = vet(
        handoff.manifest,
        handoff.acceptance,
        handoff.acceptance_sha256,
        kept,
        wrong,
        mutated,
        omitted,
    )
    data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > VETTING_MAX_BYTES and mutated:
        shorter = tuple(trimmed(item) for item in mutated)
        print(
            f"the trace is {len(data)} bytes, over the {VETTING_MAX_BYTES} byte limit: "
            "cutting the rule, detail and patch of each mutation and the dropped quotes",
            file=sys.stderr,
        )
        mutated = shorter
        record = vet(
            handoff.manifest,
            handoff.acceptance,
            handoff.acceptance_sha256,
            kept,
            wrong,
            mutated,
            omitted,
        )
        data = (record.model_dump_json(indent=2) + "\n").encode()
    while len(data) > VETTING_MAX_BYTES and (record.mutated or record.wrong):
        if record.mutated:
            dropped = record.mutated[-1].task
            what = "the mutations"
            mutated = mutated[:-1]
            omitted = (*omitted, Omitted(task=dropped, reason="left out to keep the trace small"))
        else:
            dropped = record.wrong[-1].task
            what = "the wrong implementations"
            drop(handoff, dropped)
            wrong = wrong[:-1]
        print(
            f"the trace is {len(data)} bytes, over the {VETTING_MAX_BYTES} byte limit: "
            f"leaving out {what} of task {dropped}",
            file=sys.stderr,
        )
        record = vet(
            handoff.manifest,
            handoff.acceptance,
            handoff.acceptance_sha256,
            kept,
            wrong,
            mutated,
            omitted,
        )
        data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > VETTING_MAX_BYTES:
        print(
            f"the trace is {len(data)} bytes, over the {VETTING_MAX_BYTES} byte limit",
            file=sys.stderr,
        )
        return BROKE
    try:
        path = write_attachment(handoff.directory, VETTING_FILE, data)
    except OSError as error:
        print(f"could not write the trace: {error}", file=sys.stderr)
        return BROKE
    for item in record.statements:
        if item.evaluated:
            tally = ", ".join(
                f"{sum(i.result == word for i in item.instances)} {word}"
                for word in ("true", "false", "undecidable", "error")
            )
            print(f"task {item.task}: {len(item.instances)} instances evaluated: {tally}")
    if not record.requirements_listed:
        print(f"{NOT_LISTED}: spec.yaml has no requirements, so there is nothing to trace")
    for item in record.statements:
        if item.attack is not None:
            print(f"task {item.task}: {_reading(item)}")
    for found in record.wrong:
        print(f"task {found.task}: {reading(found)}")
    for changed in record.mutated:
        print(f"task {changed.task}: {mutate_reading(changed)}")
    for line in flags(record):
        print(line)
    print(
        f"wrote {path}; run {relay_command('prepare')} {handoff.directory} --repo REPO again so the bundle lists it"
    )
    if isinstance(failure, KeyboardInterrupt):
        raise failure
    if failure is not None:
        print(
            f"the model attempts stopped early: {type(failure).__name__}: {failure}",
            file=sys.stderr,
        )
        return BROKE
    return 0

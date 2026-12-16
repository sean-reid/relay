"""Single edits to a reference solution, run through the checks of each code task. A reference
that passes every check is broken one rule at a time; an edit that every check that counts still
passes shows a rule the checks do not enforce."""

import contextlib
import hashlib
import json
import math
import threading
import time
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.mutate_prompt import (
    SYSTEM,
    ProposalError,
    Proposer,
    SpendCapError,
    prompt,
    template_digest,
)
from relay_controller.mutate_reference import Reference
from relay_controller.mutate_validate import Proposal, parse, validate
from relay_controller.prove_classify import Kind, Verdict
from relay_controller.prove_fakes import Skipped, targets, verdict_overlay
from relay_controller.prove_handoff import Handoff
from relay_controller.runners import Runner, is_js_test_run, is_pytest, recognise
from relay_controller.vet_diffs import MAX_FILE_BYTES, Files, flat, lay_files, unified
from relay_controller.vet_runner import remove_ours
from relay_controller.vet_wrong import commands_of
from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.acceptance import CheckDefinition
from relay_domain.bundle import ContextManifest
from relay_domain.loading import load_json
from relay_domain.manifest import Task, TaskKind
from relay_domain.vetting_mutate import (
    MAX_PATCH_CHARS,
    Dropped,
    MutatedTask,
    Mutation,
    Outcome,
)
from relay_domain.vetting_wrong import MAX_PATH_CHARS
from relay_store.gitio import GitError

MAX_RULE_CHARS = 300
PLAIN = {"expected_failure": None, "feedback_pattern": None}
CONTEXT_FILE = "context.json"


@dataclass(frozen=True)
class Limits:
    """What bounds the pass over one task: what the proposal may cost, how many mutations run,
    how long the task and each mutation may take, and how many mutations run at once."""

    spend_usd: Decimal
    mutations: int
    task_seconds: int
    mutation_seconds: int
    jobs: int


@dataclass(frozen=True)
class Named:
    """Checks the owner names: `also` count though they pass the pinned commit, `skip` never."""

    also: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Failed:
    """Why a task's proposal could not be had."""

    reason: str


class ReferenceFailedError(Exception):
    """A check does not pass the reference, so the reference or the check is wrong."""

    def __init__(self, check: str, reason: str) -> None:
        super().__init__(f"check {check} does not pass the reference: {reason}")
        self.check = check


def mutate_key(handoff: Handoff, task_id: str) -> str:
    """A hash of what the handoff contributes to the mutations of a task: the commit, the brief,
    the task, and its checks as the acceptance file and the held-out files define them."""
    task = next(item for item in handoff.manifest.tasks if item.id == task_id)
    brief = (handoff.directory / handoff.manifest.brief).read_bytes()
    text = json.dumps(
        [
            handoff.commit,
            hashlib.sha256(brief).hexdigest(),
            task.model_dump(mode="json"),
            handoff.acceptance_sha256,
            sorted(handoff.held_out_sha256.items()),
        ],
        sort_keys=True,
    )
    return hashlib.sha256(text.encode()).hexdigest()


def mutate_inputs(handoff: Handoff, reference: str, model: str, named: Named, seconds: int) -> str:
    """A hash of what the flags contribute and what the model is given besides the brief: the
    reference, the model, the checks the owner named, the time a mutation may take, the context
    list and the prompt."""
    try:
        context = hashlib.sha256((handoff.directory / CONTEXT_FILE).read_bytes()).hexdigest()
    except OSError:
        context = ""
    text = json.dumps(
        [
            reference,
            model,
            sorted(named.also),
            sorted(named.skip),
            seconds,
            context,
            template_digest(),
        ],
        sort_keys=True,
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _tests(item: CheckDefinition) -> bool:
    """Whether the check is a held-out check or runs a test runner the classifier knows, so a
    linter or a type check that fails on the stubs is not taken for one."""
    return (
        item.held_out is not None
        or is_pytest(item.argv)
        or is_js_test_run(item)
        or recognise(item) is not Runner.UNKNOWN
    )


def _text(data: bytes | None) -> str | None:
    try:
        return None if data is None else data.decode("utf-8")
    except UnicodeDecodeError:
        return None


class MutateAttack:
    """The mutations for one handoff. `propose` is the only call to a model; everything else
    runs here, in `runner`, on trees of the pinned commit with the reference laid over."""

    def __init__(
        self,
        handoff: Handoff,
        workspace: Workspace,
        runner: CheckRunner,
        propose: Proposer,
        reference: Reference,
        scratch: Path,
        limits: Limits,
        named: Named,
        model: str,
    ) -> None:
        self._handoff = handoff
        self._workspace = workspace
        self._runner = runner
        self._propose = propose
        self._reference = reference
        self._scratch = scratch
        self._limits = limits
        self._named = named
        self._model = model
        self._tracked = sorted(workspace.paths(handoff.commit))
        self._counted: dict[str, tuple[list[CheckDefinition], list[CheckDefinition]]] = {}
        self._stop = threading.Event()
        self.partial: MutatedTask | None = None
        self._asked: tuple[int, Dropped, list[str]] = (0, Dropped(), [])

    def _task(self, task_id: str) -> Task:
        return next(item for item in self._handoff.manifest.tasks if item.id == task_id)

    def _verdicts(
        self, checks: Sequence[CheckDefinition], name: str, files: Files
    ) -> dict[str, Verdict]:
        return verdict_overlay(
            self._workspace,
            self._handoff.commit,
            [item.model_copy(update=PLAIN) for item in checks],
            self._handoff.held_out,
            self._runner,
            self._scratch / "logs",
            f"vet-{name}",
            f"mutate/{name}",
            lay_files(files),
        )

    def prepare(self) -> None:
        """Run every command check of every code task on the pinned commit with the reference
        laid over, then on the pinned commit alone, and work out for each task the checks that
        count: those that fail as a test at the pinned commit, are not guards and are held out or
        run a known test runner, plus any the
        owner names, less any the owner skips. Raises ReferenceFailedError at the first check
        that does not pass the reference."""
        unique: dict[str, CheckDefinition] = {}
        for task in self._handoff.manifest.tasks:
            for item in commands_of(self._handoff, task):
                unique.setdefault(item.id, item)
        if not unique:
            return
        everything = list(unique.values())
        passed = self._verdicts(everything, "reference", self._reference.files)
        for item in everything:
            found = passed.get(item.id)
            if found is None:
                raise ReferenceFailedError(item.id, "the run did not conclude")
            if found.kind is not Kind.PASSES:
                raise ReferenceFailedError(item.id, found.reason)
        failing = {
            check
            for check, found in self._verdicts(everything, "pinned", {}).items()
            if found.kind is Kind.FAILS
        }
        for task in self._handoff.manifest.tasks:
            counting: list[CheckDefinition] = []
            ignored: list[CheckDefinition] = []
            for item in commands_of(self._handoff, task):
                wanted = item.id in self._named.also or (
                    item.id in failing and not item.regression_guard and _tests(item)
                )
                (counting if wanted and item.id not in self._named.skip else ignored).append(item)
            self._counted[task.id] = (counting, ignored)

    def _context(self, task: Task) -> dict[str, str]:
        path = self._handoff.directory / CONTEXT_FILE
        try:
            listed = ContextManifest.model_validate(load_json(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return {}
        found: dict[str, str] = {}
        for entry in listed.tasks.get(task.id, ()):
            try:
                data = self._workspace.blob(self._handoff.commit, entry.path, MAX_FILE_BYTES)
            except (WorkspaceError, GitError):
                continue
            text = _text(data)
            if text is not None:
                found[entry.path] = text
        return found

    def _base(self, path: str) -> bytes | None:
        """The file as the reference has it, or as the pinned commit does when the reference
        does not."""
        if path in self._reference.files:
            return self._reference.files[path][0]
        try:
            return self._workspace.blob(self._handoff.commit, path, MAX_FILE_BYTES)
        except (WorkspaceError, GitError):
            return None

    def task(self, task_id: str) -> MutatedTask | Skipped | Failed:
        """The task's mutations and what became of them, or why there are none."""
        task = self._task(task_id)
        if task.kind is not TaskKind.CODE:
            return Skipped("mutations are proposed for code tasks only")
        counting, ignored = self._counted.get(task_id, ([], []))
        if not counting:
            return Skipped("no check of the task counts: none fails as a test at the pinned commit")
        definitions = [self._handoff.acceptance.check(name) for name in task.acceptance_checks]
        allowed = set(
            targets(
                task,
                definitions,
                counting,
                [*self._tracked, *self._reference.files],
                self._handoff.held_out,
            )
        )
        shown = {
            path: text
            for path in sorted(self._reference.files)
            if path in allowed and (text := _text(self._reference.files[path][0])) is not None
        }
        if not shown:
            return Skipped("the reference has no file the task may write")
        brief = (self._handoff.directory / self._handoff.manifest.brief).read_text(
            encoding="utf-8", errors="replace"
        )
        context = self._context(task)
        hidden = sum(1 for item in commands_of(self._handoff, task) if item.held_out is not None)
        started = time.monotonic()
        try:
            reply = self._propose(
                SYSTEM,
                prompt(brief, context, shown, hidden, self._limits.mutations),
                limit_usd=self._limits.spend_usd,
                seconds=self._limits.task_seconds,
            )
        except SpendCapError:
            return self._made(task, counting, ignored, "spend", 0, Dropped(), 0, [], Decimal("0"))
        except ProposalError as error:
            return Failed(flat(str(error)))
        items = parse(reply.text)
        asked = items if items is not None else [None]
        checked = validate(
            asked,
            lambda path: _text(self._base(path)),
            allowed.__contains__,
            [brief, *context.values()],
        )
        self._asked = (len(asked), Dropped(**checked.dropped), checked.unquoted)
        wanted = checked.kept[: self._limits.mutations]
        left = len(checked.kept) - len(wanted)
        ran = self._run(task, counting, wanted, started + self._limits.task_seconds)
        done = [item for item in ran if item is not None]
        short = len(ran) - len(done)
        cut = "time" if short else "count" if left else "none"
        return self._made(
            task,
            counting,
            ignored,
            cut,
            len(asked),
            Dropped(**checked.dropped),
            short + left,
            done,
            reply.spent,
            checked.unquoted,
        )

    def _made(
        self,
        task: Task,
        counting: Sequence[CheckDefinition],
        ignored: Sequence[CheckDefinition],
        cut: str,
        proposed: int,
        dropped: Dropped,
        not_run: int,
        done: list[Mutation],
        spent: Decimal,
        unquoted: Sequence[str] = (),
    ) -> MutatedTask:
        return MutatedTask.model_validate(
            {
                "task": task.id,
                "key": mutate_key(self._handoff, task.id),
                "reference": self._reference.path[:300],
                "reference_sha256": self._reference.digest,
                "inputs": mutate_inputs(
                    self._handoff,
                    self._reference.digest,
                    self._model,
                    self._named,
                    self._limits.mutation_seconds,
                ),
                "model": self._model,
                "limit_usd": self._limits.spend_usd,
                "spent_usd": spent,
                "max_mutations": self._limits.mutations,
                "task_seconds": self._limits.task_seconds,
                "mutation_seconds": self._limits.mutation_seconds,
                "cut": cut,
                "proposed": proposed,
                "dropped": dropped,
                "unquoted": [flat(quote, MAX_RULE_CHARS) for quote in unquoted],
                "not_run": not_run,
                "counted": [item.id for item in counting],
                "ignored": [item.id for item in ignored],
                "mutations": done,
            }
        )

    def _run(
        self,
        task: Task,
        counting: Sequence[CheckDefinition],
        wanted: list[Proposal],
        deadline: float,
    ) -> list[Mutation | None]:
        """Run each proposal, several at once. One that the task's time ran out before is None."""
        self._stop.clear()
        pool = ThreadPoolExecutor(max_workers=self._limits.jobs)
        futures: list[Future[Mutation | None]] = [
            pool.submit(self._one, task, counting, number, item, deadline)
            for number, item in enumerate(wanted, start=1)
        ]
        try:
            return [future.result() for future in futures]
        except BaseException:
            self._stop.set()
            with contextlib.suppress(Exception):
                remove_ours()
            for future in futures:
                future.cancel()
            pool.shutdown(wait=True, cancel_futures=True)
            self.partial = self._interrupted(task, counting, futures)
            raise
        finally:
            pool.shutdown(wait=True)

    def _interrupted(
        self,
        task: Task,
        counting: Sequence[CheckDefinition],
        futures: Sequence[Future[Mutation | None]],
    ) -> MutatedTask | None:
        proposed, dropped, unquoted = self._asked
        done = [
            found
            for future in futures
            if future.done() and not future.cancelled() and future.exception() is None
            if (found := future.result()) is not None
        ]
        ignored = self._counted[task.id][1]
        return self._made(
            task,
            counting,
            ignored,
            "interrupted",
            proposed,
            dropped,
            proposed - dropped.total - len(done),
            done,
            Decimal("0"),
            unquoted,
        )

    def _one(
        self,
        task: Task,
        counting: Sequence[CheckDefinition],
        number: int,
        item: Proposal,
        deadline: float,
    ) -> Mutation | None:
        label = f"mutation-{number}"
        now = time.monotonic()
        if now >= deadline or self._stop.is_set():
            return None
        before = self._base(item.file)
        text = _text(before)
        if before is None or text is None:
            return Mutation(
                label=label,
                file=flat(item.file, MAX_PATH_CHARS),
                rule=flat(item.rule, MAX_RULE_CHARS),
                outcome="errored",
                detail="the file could not be read",
            )
        after = text.replace(item.old, item.new, 1).encode()
        mode = self._reference.files.get(item.file, (b"", "100644"))[1]
        files = {**self._reference.files, item.file: (after, mode)}
        limit = min(self._limits.mutation_seconds, max(deadline - now, 1))
        outcome, rejected_by, detail = self._outcome(task, counting, label, files, limit)
        if self._stop.is_set():
            return None
        patch = "".join(unified(item.file, before, after))
        return Mutation(
            label=label,
            file=flat(item.file, MAX_PATH_CHARS),
            rule=flat(item.rule, MAX_RULE_CHARS),
            outcome=outcome,
            rejected_by=rejected_by,
            patch=patch[:MAX_PATCH_CHARS] if outcome == "survived" else None,
            patch_cut=outcome == "survived" and len(patch) > MAX_PATCH_CHARS,
            detail=flat(detail),
        )

    def _outcome(
        self,
        task: Task,
        counting: Sequence[CheckDefinition],
        label: str,
        files: Files,
        limit: float,
    ) -> tuple[Outcome, str | None, str]:
        """Run the checks that count, one at a time, until one fails the mutation as a test, does
        not build, runs out of time, or breaks some other way."""
        started = time.monotonic()
        for item in counting:
            left = limit - (time.monotonic() - started)
            if left <= 0:
                return "timed_out", None, f"over {limit:g} seconds"
            if self._stop.is_set():
                return "errored", None, "the pass was stopped"
            bounded = item.model_copy(
                update={"timeout_seconds": max(1, min(item.timeout_seconds, math.ceil(left)))}
            )
            found = self._verdicts([bounded], f"{task.id}-{label}", files).get(item.id)
            if found is None:
                return "errored", None, f"check {item.id} did not conclude"
            if found.timed_out:
                return "timed_out", None, f"check {item.id}: {found.reason}"
            if found.kind is Kind.FAILS:
                return "rejected", item.id, ""
            if found.kind is Kind.WRONG_REASON and not found.environment:
                return "did_not_build", None, f"check {item.id}: {found.reason}"
            if found.kind is not Kind.PASSES:
                return "errored", None, f"check {item.id}: {found.reason}"
        return "survived", None, ""

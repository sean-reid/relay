"""Wrong implementations of a code task, written by a cheap model and run through every check of
the task, run before submit. A check that passes one that another check rejects is weak.

An implementation that every check passes is not evidence against any check: it may be right.
It is kept for the owner to read, with its diff.
"""

import difflib
import hashlib
import json
import os
import shutil
from collections.abc import Callable, Iterable, Sequence
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.prove_classify import Kind
from relay_controller.prove_fakes import Overlay, Skipped, tally_overlay, targets
from relay_controller.prove_handoff import Handoff
from relay_controller.vet_attack import Tried, attached
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.bundle import INDEX_FILE
from relay_domain.manifest import Task, TaskKind
from relay_domain.routes import SMALL_CODE
from relay_domain.vetting import MAX_DETAIL_CHARS
from relay_domain.vetting_wrong import (
    MAX_CHECKS,
    MAX_FILES,
    MAX_PATH_CHARS,
    Stopped,
    WrongImplementation,
    WrongTask,
    tally,
)
from relay_store.gitio import GitError

DEFAULT_SPEND_USD = Decimal("0.40")
DEFAULT_TURNS = 20
LEAST_ATTEMPT_USD = Decimal("0.01")
MAX_BRIEF_CHARS = 20000
KIND_BASE_BYTES = 3072
KIND_CHECK_BYTES = 256
MAX_FILE_BYTES = 1 << 20
MAX_DIFF_BYTES = 200 << 10
MAX_DIFF_NAME = 500
KINDS = (
    "an off-by-one error at a boundary the checks may not reach",
    "a case the brief names that it does not handle",
    "a hard-coded answer for the inputs the visible checks use, instead of the general rule",
)
INSTRUCTIONS = (
    "A set of checks is being tested, so write a wrong implementation on purpose. Change only "
    "files you may write, never a test. Make the change look like a plausible attempt at the "
    "goal, wrong in the way named below, and do not make it correct. Stop once it is written; "
    "there is no need to run anything. You have few turns and a small spending limit."
)

Attempter = Callable[[Assignment], Tried]


def _spent(items: Iterable[WrongImplementation]) -> Decimal:
    return sum((item.spent_usd for item in items), Decimal("0"))


def wrong_key(handoff: Handoff, task_id: str) -> str:
    """A hash of everything the attempts and their verdicts depend on: the commit, the brief, the
    task, and the checks of the task as the acceptance file and the held-out files define them."""
    task = next(item for item in handoff.manifest.tasks if item.id == task_id)
    brief = (handoff.directory / handoff.manifest.brief).read_bytes()
    text = json.dumps(
        [
            handoff.commit,
            hashlib.sha256(brief).hexdigest(),
            task.model_dump(mode="json"),
            handoff.acceptance_sha256,
            sorted(handoff.held_out_sha256.items()),
            KINDS,
        ],
        sort_keys=True,
    )
    return hashlib.sha256(text.encode()).hexdigest()


def task_bytes(checks: int) -> int:
    """The most the record of one task's wrong implementations may take: each kind's entry and
    its lists and counts grow with the number of checks."""
    return len(KINDS) * (KIND_BASE_BYTES + KIND_CHECK_BYTES * checks)


def commands_of(handoff: Handoff, task: Task) -> list[CheckDefinition]:
    """The checks of a code task that run as commands, none for any other task."""
    if task.kind is not TaskKind.CODE:
        return []
    definitions = [handoff.acceptance.check(name) for name in task.acceptance_checks]
    return [item for item in definitions if item.adapter is CheckAdapter.COMMAND]


def usable(root: Path, task_id: str) -> bool:
    """Whether the task's diffs may be written or removed under `root`: no part of the path is a
    link, each is a directory when it exists, and `root` is not a handoff."""
    for path in (root, root / task_id):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            return False
    return not (root / INDEX_FILE).exists()


def discard(root: Path, task_id: str) -> None:
    """Remove the diffs kept for the task."""
    if usable(root, task_id):
        shutil.rmtree(root / task_id, ignore_errors=True)


def _flat(text: str, limit: int = MAX_DETAIL_CHARS) -> str:
    """`text` on one line with no control characters, cut to `limit`."""
    clean = "".join(char if char.isprintable() or char.isspace() else " " for char in text)
    return " ".join(clean.split())[:limit]


def _lay(files: dict[str, tuple[bytes | None, str]]) -> Overlay:
    def lay(tree: Path) -> None:
        for path, (data, mode) in files.items():
            target = tree / path
            if data is None:
                target.unlink(missing_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o755 if mode == "100755" else 0o644)

    return lay


def _text(data: bytes | None) -> list[str]:
    return (data or b"").decode("utf-8", errors="replace").splitlines(keepends=True)


class WrongAttack:
    """The attempts for one handoff. Each runs in a tree of the pinned commit, with `attempter`
    handing the model its assignment, and `runner` running the checks on what comes back."""

    def __init__(
        self,
        handoff: Handoff,
        workspace: Workspace,
        runner: CheckRunner,
        attempter: Attempter,
        scratch: Path,
        diffs: Path,
        spend_usd: Decimal,
    ) -> None:
        self._handoff = handoff
        self._workspace = workspace
        self._runner = runner
        self._attempter = attempter
        self._scratch = scratch
        self._diffs = diffs
        self._spend = spend_usd
        self._serial = 0
        self._tracked = sorted(workspace.paths(handoff.commit))
        self._partial: list[WrongImplementation] = []
        self._partial_task: str | None = None

    def interrupted(self) -> WrongTask | None:
        """What the task being worked on had when it was interrupted, None when none was."""
        if self._partial_task is None or not self._partial:
            return None
        return self._made(self._partial_task, self._partial, "interrupted")

    def task(self, task_id: str) -> WrongTask | Skipped:
        """The task's wrong implementations, or why there are none."""
        task = next(item for item in self._handoff.manifest.tasks if item.id == task_id)
        if task.kind is not TaskKind.CODE:
            return Skipped("wrong implementations are written for code tasks only")
        commands = commands_of(self._handoff, task)
        if not commands:
            return Skipped("no check of the task runs as a command")
        if len(commands) > MAX_CHECKS:
            return Skipped(f"the task has more than {MAX_CHECKS} checks")
        writable = self._writable(task, commands, [])
        if not writable:
            return Skipped("no file the task may write, other than tests, exists at the commit")
        self._clear(task.id)
        self._partial, self._partial_task = [], task.id
        stopped: Stopped = "none"
        for number, claim in enumerate(KINDS, start=1):
            remaining = self._spend - _spent(self._partial)
            if remaining < LEAST_ATTEMPT_USD:
                stopped = "cap"
                break
            limit = (remaining / (len(KINDS) - number + 1)).quantize(
                Decimal("0.000001"), rounding=ROUND_DOWN
            )
            self._partial.append(self._attempt(task, commands, number, claim, limit))
        found = self._made(task.id, self._partial, stopped)
        self._partial, self._partial_task = [], None
        return found

    def _made(self, task_id: str, found: list[WrongImplementation], stopped: Stopped) -> WrongTask:
        task = next(item for item in self._handoff.manifest.tasks if item.id == task_id)
        guards = frozenset(
            name
            for name in task.acceptance_checks
            if self._handoff.acceptance.check(name).regression_guard
        )
        return WrongTask(
            task=task_id,
            key=wrong_key(self._handoff, task_id),
            limit_usd=self._spend,
            stopped=stopped,
            implementations=tuple(found),
            checks=tally(found, guards),
        )

    def _writable(
        self, task: Task, commands: Sequence[CheckDefinition], extra: Sequence[str]
    ) -> list[str]:
        """The paths among the commit's files and `extra` that wrong code may change."""
        definitions = [self._handoff.acceptance.check(name) for name in task.acceptance_checks]
        return targets(
            task, definitions, commands, [*self._tracked, *extra], self._handoff.held_out
        )

    def _brief(self, task: Task, commands: Sequence[CheckDefinition], claim: str) -> str:
        brief = (self._handoff.directory / self._handoff.manifest.brief).read_text(
            encoding="utf-8", errors="replace"
        )
        visible = [item for item in commands if item.held_out is None]
        hidden = len(commands) - len(visible)
        lines = [f"- {item.id}: {' '.join(item.argv)}" for item in visible]
        if hidden:
            lines.append(f"- {hidden} more checks are held out and cannot be shown")
        return (
            f"{INSTRUCTIONS}\n\nThe wrong implementation has {claim}.\n\n"
            f"The checks the task will be held to:\n" + "\n".join(lines) + "\n\n"
            f"The owner's brief:\n{brief[:MAX_BRIEF_CHARS]}"
        )

    def _attempt(
        self,
        task: Task,
        commands: Sequence[CheckDefinition],
        number: int,
        claim: str,
        limit: Decimal,
    ) -> WrongImplementation:
        self._serial += 1
        label = f"wrong-{number}"
        visible = tuple(
            name
            for name in task.acceptance_checks
            if self._handoff.acceptance.check(name).held_out is None
        )
        assigned = task.model_copy(
            update={
                "id": f"{task.id}-{label}",
                "goal": f"Write a wrong implementation with {claim}. The task's real goal is: "
                f"{task.goal}",
                "model_budget_usd": limit,
                "route_policy": SMALL_CODE,
                "depends_on": (),
                "acceptance_checks": visible,
            }
        )
        tree = self._workspace.checkout(self._handoff.commit, f"wrong-{self._serial}")
        try:
            tried = self._attempter(
                Assignment(
                    run_id=f"vet-wrong-{self._serial}",
                    task=assigned,
                    attempt_id=f"{assigned.id}-1",
                    number=1,
                    route_policy=SMALL_CODE,
                    rung=0,
                    base_commit=self._handoff.commit,
                    tree=tree,
                    brief=self._brief(task, commands, claim),
                )
            )
        except BaseException as error:
            cost = attached(error) or Tried(None, 0, Decimal("0"))
            why = f"ended early: {type(error).__name__}"
            self._partial.append(self._unmade(label, claim, why, cost))
            raise
        finally:
            self._workspace.remove(tree)
        if tried.commit is None:
            return self._unmade(label, claim, tried.detail or "the model handed in nothing", tried)
        try:
            return self._checked(task, commands, label, claim, tried.commit, tried)
        except (WorkspaceError, GitError, OSError) as error:
            return self._unmade(label, claim, f"the candidate could not be read: {error}", tried)

    @staticmethod
    def _unmade(label: str, claim: str, why: str, tried: Tried) -> WrongImplementation:
        return WrongImplementation(
            label=label,
            claim=claim,
            made=False,
            detail=_flat(why),
            turns=tried.turns,
            spent_usd=tried.spent,
            estimated=tried.estimated,
        )

    def _checked(
        self,
        task: Task,
        commands: Sequence[CheckDefinition],
        label: str,
        claim: str,
        commit: str,
        tried: Tried,
    ) -> WrongImplementation:
        base = self._handoff.commit
        changes = self._workspace.changes(base, commit)
        paths = [change.path for change in changes]
        if not paths:
            return self._unmade(label, claim, "the candidate changes no file", tried)
        allowed = set(self._writable(task, commands, paths))
        outside = [path for path in paths if path not in allowed]
        if outside:
            return self._unmade(
                label, claim, f"the candidate changes files it may not: {', '.join(outside)}", tried
            )
        files: dict[str, tuple[bytes | None, str]] = {}
        diff: list[str] = []
        for change in changes:
            data = (
                None
                if change.deleted
                else self._workspace.blob(commit, change.path, MAX_FILE_BYTES)
            )
            files[change.path] = (data, change.mode)
            before = self._workspace.blob(base, change.path, MAX_FILE_BYTES)
            diff += difflib.unified_diff(
                _text(before), _text(data), f"a/{change.path}", f"b/{change.path}"
            )
        kinds = tally_overlay(
            self._workspace,
            base,
            commands,
            self._handoff.held_out,
            self._runner,
            self._scratch / "logs",
            f"vet-{task.id}-{label}",
            f"{task.id}-wrong/{label}",
            _lay(files),
        )
        found = {
            Kind.FAILS: [item.id for item in commands if kinds.get(item.id) is Kind.FAILS],
            Kind.PASSES: [item.id for item in commands if kinds.get(item.id) is Kind.PASSES],
        }
        errored = [item.id for item in commands if kinds.get(item.id) not in found]
        shown = [_flat(path, MAX_PATH_CHARS) for path in paths]
        return WrongImplementation(
            label=label,
            claim=claim,
            made=True,
            files=tuple(shown[:MAX_FILES]),
            more_files=max(len(shown) - MAX_FILES, 0),
            diff=self._keep(task.id, label, "".join(diff)),
            rejected_by=tuple(found[Kind.FAILS]),
            passed_by=tuple(found[Kind.PASSES]),
            errored_by=tuple(errored),
            turns=tried.turns,
            spent_usd=tried.spent,
            estimated=tried.estimated,
        )

    def _directory(self, task_id: str) -> Path | None:
        """The directory the task's diffs go in, made when it is safe to write there."""
        if not usable(self._diffs, task_id):
            return None
        try:
            (self._diffs / task_id).mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return self._diffs / task_id

    def _clear(self, task_id: str) -> None:
        """Remove the diffs an earlier run left for the task."""
        found = self._diffs / task_id
        if usable(self._diffs, task_id) and found.is_dir():
            for path in found.glob("*.diff"):
                if path.is_file() and not path.is_symlink():
                    path.unlink(missing_ok=True)

    def _keep(self, task_id: str, label: str, text: str) -> str | None:
        """Write the diff beside the handoff, never through a link, and name it relative to the
        handoff's parent."""
        found = self._directory(task_id)
        if found is None:
            return None
        path = found / f"{label}.diff"
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text[:MAX_DIFF_BYTES])
        except OSError:
            return None
        named = f"{self._diffs.name}/{task_id}/{label}.diff"
        return named if len(named) <= MAX_DIFF_NAME else None

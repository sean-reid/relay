"""Whether the commits of an earlier run's tasks apply onto a new source, before anything runs."""

import contextlib
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_domain.acceptance import CheckDefinition
from relay_domain.identifiers import glob_covers, is_reserved
from relay_domain.tasks import KeptBundle
from relay_store.bundles import BundleDamagedError, Bundles
from relay_store.errors import StoreError
from relay_store.gitio import GitError, git, text

_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "relay",
    "GIT_AUTHOR_EMAIL": "relay@localhost",
    "GIT_COMMITTER_NAME": "relay",
    "GIT_COMMITTER_EMAIL": "relay@localhost",
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "gc.auto",
    "GIT_CONFIG_VALUE_0": "0",
    "GIT_CONFIG_KEY_1": "maintenance.auto",
    "GIT_CONFIG_VALUE_1": "false",
}


@dataclass(frozen=True)
class Candidate:
    """A task of an earlier run whose commit is to be carried. `run_id` is where its bundle is
    kept; `depends_on` names the candidates it builds on."""

    task_id: str
    run_id: str
    bundle: KeptBundle
    commit: str
    base_commit: str
    depends_on: tuple[str, ...] = ()


def _last(error: Exception) -> str:
    lines = str(error).splitlines()
    return lines[-1] if lines else type(error).__name__


class _Screen:
    def __init__(self, root: Path) -> None:
        self.repo = root / "repo.git"
        git(root, "init", "--quiet", "--bare", str(self.repo), env=_ENV)

    def fetch(self, bundle: Path, name: str) -> None:
        git(self.repo, "fetch", "--quiet", str(bundle), f"+refs/*:refs/relay/{name}/*", env=_ENV)

    def has(self, commit: str) -> bool:
        done = git(self.repo, "cat-file", "-e", f"{commit}^{{commit}}", env=_ENV, check=False)
        return done.returncode == 0

    def ancestor(self, ancestor: str, commit: str) -> bool:
        done = git(
            self.repo, "merge-base", "--is-ancestor", ancestor, commit, env=_ENV, check=False
        )
        if done.returncode > 1:
            raise GitError(done.stderr.decode(errors="replace").strip())
        return done.returncode == 0

    def paths(self, base: str, commit: str) -> list[str]:
        listing = git(
            self.repo,
            "diff-tree",
            "-r",
            "-z",
            "--name-only",
            "--no-renames",
            base,
            commit,
            env=_ENV,
        ).stdout
        return [item.decode(errors="surrogateescape") for item in listing.split(b"\0") if item]

    def merge(self, onto: str, commit: str) -> str | None:
        if self.ancestor(commit, onto):
            return onto
        if self.ancestor(onto, commit):
            return commit
        done = git(self.repo, "merge-tree", "--write-tree", onto, commit, env=_ENV, check=False)
        if done.returncode == 1:
            return None
        if done.returncode != 0:
            raise GitError(done.stderr.decode(errors="replace").strip())
        tree = done.stdout.decode().splitlines()[0]
        return text(
            self.repo, "commit-tree", tree, "-p", onto, "-p", commit, "-m", "screen", env=_ENV
        )


def _scope(paths: Sequence[str], protecting: Sequence[CheckDefinition]) -> str | None:
    for path in paths:
        if is_reserved(path):
            return f"it changes {path}, which is reserved"
        for check in protecting:
            if any(glob_covers(pattern, path) for pattern in check.protected_paths):
                return f"it changes {path}, which check {check.id} protects"
    return None


def screen(
    source_bundle: Path,
    source: str,
    candidates: Sequence[Candidate],
    bundles: Bundles,
    protecting: Sequence[CheckDefinition],
) -> dict[str, str]:
    """Why each of `candidates`, given in dependency order, cannot be carried onto `source`.

    A candidate is carried when its bundle reads back as it was kept, its commit and the commits
    it builds on merge cleanly onto `source` and the candidates before it, and the paths it
    changed since its own base are neither reserved nor protected by a check of the new run.
    One that cannot be carried is named with the reason, and so is every candidate that builds on it.
    """
    scratch = Path(tempfile.mkdtemp(prefix="relay-carry-"))
    try:
        return _decide(scratch, source_bundle, source, candidates, bundles, protecting)
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(scratch, ignore_errors=True)


def _decide(
    root: Path,
    source_bundle: Path,
    source: str,
    candidates: Sequence[Candidate],
    bundles: Bundles,
    protecting: Sequence[CheckDefinition],
) -> dict[str, str]:
    refused: dict[str, str] = {}
    work = _Screen(root)
    try:
        work.fetch(source_bundle, "source")
        if not work.has(source):
            raise GitError(f"the source bundle does not hold {source}")
    except GitError as error:
        return {
            item.task_id: f"the new source could not be read: {_last(error)}" for item in candidates
        }
    head = source
    for item in candidates:
        missing = [name for name in item.depends_on if name in refused]
        if missing:
            refused[item.task_id] = f"its dependency {missing[0]} runs again"
            continue
        reason, head = _apply(work, root, bundles, item, head, protecting)
        if reason is not None:
            refused[item.task_id] = reason
    return refused


def _apply(
    work: _Screen,
    root: Path,
    bundles: Bundles,
    item: Candidate,
    head: str,
    protecting: Sequence[CheckDefinition],
) -> tuple[str | None, str]:
    """The reason `item` cannot be carried, or None, and the head after it."""
    path = root / f"{item.task_id}.bundle"
    try:
        if not bundles.fetch(item.run_id, item.bundle, path):
            return ("its bundle is no longer stored", head)
    except BundleDamagedError:
        return ("its stored bundle is not the one that was kept", head)
    except StoreError as error:
        return (f"its bundle could not be read: {_last(error)}", head)
    try:
        work.fetch(path, item.task_id)
        if not work.has(item.commit) or not work.has(item.base_commit):
            return ("its bundle does not hold its commit", head)
        problem = _scope(work.paths(item.base_commit, item.commit), protecting)
        if problem:
            return (problem, head)
        merged = work.merge(head, item.commit)
    except GitError as error:
        return (f"it does not apply onto the new source: {_last(error)}", head)
    if merged is None:
        return ("it does not apply onto the new source: the merge conflicts", head)
    return None, merged

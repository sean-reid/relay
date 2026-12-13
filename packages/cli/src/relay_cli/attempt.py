"""agentctl attempt open: an attempt of a run as a checkout on this machine, and its check run again."""

import hashlib
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from relay_cli.attempt_text import LOGS, METADATA, describe, failed, log_path
from relay_cli.bundle_read import open_plain
from relay_cli.remote import ApiClient, attempt_bundle, opened_attempt
from relay_cli.remote import resolve as remote_resolve
from relay_cli.repository import repository_problems
from relay_domain.opening import OpenedAttempt
from relay_domain.tasks import CheckRecord, KeptBundle
from relay_store.backend import Backend
from relay_store.bundles import BundleDamagedError
from relay_store.gitio import GitError, git
from relay_store.opening import read_attempt
from relay_store.records import resolve as resolve_run

ATTEMPT_FILE = "RELAY-ATTEMPT.md"
LOG_BYTES = 16 << 20
NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


class OpenError(Exception):
    """The attempt cannot be opened, and why; nothing is left behind."""


class Source(Protocol):
    """Where an attempt is read from: the file store, or the API."""

    def run_id(self, reference: str) -> str: ...

    def attempt(self, run_id: str, task: str, number: int | None) -> OpenedAttempt: ...

    def bundle(self, run_id: str, opened: OpenedAttempt, target: Path) -> bool:
        """Write the attempt's bundle to `target`. False when none is stored."""
        ...

    def log(self, run_id: str, record: CheckRecord) -> bytes | None:
        """The log the check wrote when it ran, or None when it is not kept."""
        ...


class StoreSource:
    def __init__(self, backend: Backend) -> None:
        self._backend = backend

    def run_id(self, reference: str) -> str:
        return resolve_run(self._backend.records, reference)

    def attempt(self, run_id: str, task: str, number: int | None) -> OpenedAttempt:
        return read_attempt(self._backend.records, self._backend.inputs, run_id, task, number)

    def bundle(self, run_id: str, opened: OpenedAttempt, target: Path) -> bool:
        assert opened.bundle is not None
        return self._backend.bundles.fetch(run_id, opened.bundle, target)

    def log(self, run_id: str, record: CheckRecord) -> bytes | None:
        if record.output is None:
            return None
        try:
            with open_plain(self._backend.scratch.run_directory(run_id), record.output) as handle:
                data = handle.read(LOG_BYTES + 1)
        except (ValueError, OSError):
            return None
        return None if len(data) > LOG_BYTES else data


class ApiSource:
    """Reads through the API, which keeps no check logs."""

    def __init__(self, client: ApiClient) -> None:
        self._client = client

    def run_id(self, reference: str) -> str:
        return remote_resolve(self._client, reference)

    def attempt(self, run_id: str, task: str, number: int | None) -> OpenedAttempt:
        return opened_attempt(self._client, run_id, task, number)

    def bundle(self, run_id: str, opened: OpenedAttempt, target: Path) -> bool:
        assert opened.bundle is not None
        data = attempt_bundle(self._client, run_id, opened.task.id, opened.attempt.number)
        if data is None:
            return False
        kept: KeptBundle = opened.bundle
        if len(data) != kept.size or hashlib.sha256(data).hexdigest() != kept.sha256:
            raise BundleDamagedError(f"{kept.name} is not the size and SHA-256 that were kept")
        target.write_bytes(data)
        return True

    def log(self, run_id: str, record: CheckRecord) -> bytes | None:
        return None


@dataclass(frozen=True)
class Opened:
    directory: Path
    view: OpenedAttempt
    branch: str
    logs: tuple[str, ...]


def _git(directory: Path, *args: str) -> None:
    try:
        git(directory, *NO_HOOKS, *args)
    except GitError as error:
        raise OpenError(str(error)) from None


def _destination(into: Path | None, attempt_id: str) -> Path:
    """A directory that did not exist, created here so nothing else can take it."""
    if into is None:
        return Path(tempfile.mkdtemp(prefix=f"relay-{attempt_id}-"))
    try:
        into.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise OpenError(f"{into} exists; give --into a path that does not") from None
    except OSError as error:
        raise OpenError(f"cannot create {into}: {error.strerror or error}") from None
    return into


def _checkout(repo: Path, directory: Path, opened: OpenedAttempt, bundle: Path, branch: str) -> str:
    """Clone `repo` into `directory`, bring in the bundle, and check out the attempt's commit on
    `branch`. Returns the commit."""
    commit = opened.attempt.result.candidate_commit if opened.attempt.result else None
    assert commit is not None
    _git(repo, "clone", "--quiet", "--no-checkout", "--no-tags", str(repo), str(directory))
    _git(directory, "remote", "remove", "origin")
    _git(directory, "fetch", "--quiet", "--no-tags", str(bundle), "+refs/*:refs/relay/attempt/*")
    _git(directory, "checkout", "--quiet", "--force", "-b", branch, commit)
    return commit


def _write(directory: Path, relative: str, data: bytes | str) -> None:
    target = directory / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data if isinstance(data, bytes) else data.encode())


def _keep_logs(
    source: Source, run_id: str, opened: OpenedAttempt, directory: Path
) -> dict[str, bool]:
    """Copy each recorded log that is still what was recorded. A held-out check's is left out."""
    held = {item.id for item in opened.checks if item.held_out is not None}
    kept: dict[str, bool] = {}
    for record in opened.attempt.checks:
        data = None if record.check_id in held else source.log(run_id, record)
        if data is not None and record.output_sha256 not in (
            None,
            hashlib.sha256(data).hexdigest(),
        ):
            data = None
        if data is not None:
            _write(directory, log_path(record.check_id), data)
        kept[record.check_id] = data is not None
    return kept


def command_again(run_id: str, opened: OpenedAttempt) -> str:
    return (
        f"agentctl attempt open {shlex.quote(run_id)} {shlex.quote(opened.task.id)} "
        f"{opened.attempt.number}"
    )


def open_attempt(
    source: Source,
    reference: str,
    task: str,
    number: int | None,
    repo: Path,
    into: Path | None,
    wanted: str | None = None,
) -> Opened:
    """Check out an attempt of a run into a new directory, with the record of what failed beside
    it. Raises OpenError when it cannot, after removing what it made. With `wanted`, the check that
    will be run is validated first, so a check that cannot run leaves nothing behind."""
    run_id = source.run_id(reference)
    opened = source.attempt(run_id, task, number)
    attempt = opened.attempt
    if attempt.result is None or attempt.result.candidate_commit is None:
        raise OpenError(
            f"attempt {attempt.attempt_id} gave no commit, so there is nothing to check out"
        )
    if opened.bundle is None:
        raise OpenError(
            f"no bundle of attempt {attempt.attempt_id} was kept; only attempts rejected by a "
            "release that keeps them, and accepted tasks, can be opened"
        )
    if wanted is not None:
        from relay_controller.recheck import RecheckError, definition_of

        try:
            definition_of(opened, wanted)
        except RecheckError as error:
            raise OpenError(str(error)) from None
    if problems := repository_problems(repo, opened.repository):
        raise OpenError(problems[0])
    source_commit = opened.source_commit
    found = git(repo, "cat-file", "-e", f"{source_commit}^{{commit}}", check=False)
    if found.returncode != 0:
        raise OpenError(
            f"--repo {repo} does not have commit {source_commit}, which the run was made from; "
            "fetch it there or pass a checkout that has it"
        )
    directory = _destination(into, attempt.attempt_id)
    try:
        with tempfile.TemporaryDirectory(prefix="relay-bundle-") as staging:
            bundle = Path(staging, "attempt.bundle")
            if not source.bundle(run_id, opened, bundle):
                raise OpenError(f"the bundle of attempt {attempt.attempt_id} is no longer stored")
            branch = f"relay/{attempt.attempt_id}"
            _checkout(repo, directory, opened, bundle, branch)
        logs = _keep_logs(source, run_id, opened, directory)
        _write(directory, f"{METADATA}/attempt.json", opened.model_dump_json(indent=2) + "\n")
        _write(
            directory, ATTEMPT_FILE, describe(opened, branch, logs, command_again(run_id, opened))
        )
        with (directory / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write(f"/{ATTEMPT_FILE}\n/{METADATA}/\n")
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return Opened(directory, opened, branch, tuple(name for name, ok in logs.items() if ok))


def summary(opened: Opened) -> list[str]:
    """What `open_attempt` tells the owner, a line each."""
    attempt = opened.view.attempt
    commit = attempt.result.candidate_commit if attempt.result else ""
    lines = [
        f"opened attempt {attempt.attempt_id} of run {opened.view.run_id}",
        f"  in      {opened.directory}",
        f"  commit  {commit} on branch {opened.branch}, on top of its base {attempt.base_commit}",
    ]
    for record in failed(opened.view):
        held = any(item.id == record.check_id and item.held_out for item in opened.view.checks)
        what = "held out, not run here" if held else (record.detail or record.outcome.value)
        lines.append(f"  failed  {record.check_id}: {what}")
    lines.append(f"  read    {opened.directory / ATTEMPT_FILE}")
    if opened.logs:
        lines.append(f"  logs    {opened.directory / LOGS}")
    if any(item.held_out for item in opened.view.checks):
        lines.append("  held-out check files are never written to the checkout")
    return lines

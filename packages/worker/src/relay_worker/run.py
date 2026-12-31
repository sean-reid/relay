"""Carry a run with agent sessions in containers behind the metering gateway."""

import contextlib
import fcntl
import ipaddress
import os
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from relay_cli import config as env_file
from relay_controller.candidate_scan import CandidateScan
from relay_controller.container import available, bind_address, build_image
from relay_controller.container_checks import ContainerRunner
from relay_controller.crashes import (
    DISK_FULL_ATTEMPT,
    DISK_SHORT_ATTEMPT,
    seen_short,
    unattributed,
)
from relay_controller.deps import prepare_for
from relay_controller.environments import (
    Sandboxes,
    UnknownEnvironmentError,
    container_sandboxes,
    names_in,
)
from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_controller.lean_cache import with_lean_cache
from relay_controller.local import CARRIED, carry
from relay_controller.notices import FileNotifier, Notice
from relay_controller.questions import heal, workability
from relay_controller.sandbox_labels import sandbox_labels
from relay_controller.scripted import Script
from relay_controller.worker import (
    Assignment,
    AttemptHeldError,
    Breaker,
    Planner,
    Reviewer,
    Worker,
)
from relay_controller.workspace import Workspace
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.breaker import BreakerReport
from relay_domain.catalog import load_catalog
from relay_domain.loading import load_json
from relay_domain.results import TaskResult
from relay_domain.review import ReviewVerdict
from relay_domain.routes import DEFAULT_ROUTES
from relay_domain.runs import RunRecord
from relay_domain.splitting import SplitPlan
from relay_domain.states import RunState
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_gateway.serve import serving
from relay_store.bundles import Bundles
from relay_store.control import ControlRecords
from relay_store.evidence import EVIDENCE_DIRECTORY, EvidenceStore, FileEvidence
from relay_store.inputs import Inputs
from relay_store.loop_lock import LoopLock
from relay_store.loop_lock_hold import LoopLockHold, holding
from relay_store.notes import NoteRecords
from relay_store.records import Records
from relay_store.scratch import Scratch
from relay_worker.evidence_sync import upload_missing
from relay_worker.models import Route
from relay_worker.recovery import Invocation, recover_attempts
from relay_worker.request_journal import AttemptJournals
from relay_worker.script_hold import script_problem
from relay_worker.scripted_attempts import STARTED, ScriptedAttempts
from relay_worker.sdk_worker import (
    FundsHeldError,
    MonthClosedError,
    SdkWorker,
    check_route,
    month_closed_message,
)
from relay_worker.spend import prior_spend


def make_sandboxes(labels: Mapping[str, str]) -> Sandboxes:
    """Sandboxes whose containers and networks carry `labels`; images build when first needed."""
    return container_sandboxes(labels, build_image)


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


class RefusedError(Exception):
    """The run was not started, and nothing about it changed."""


class StoreHeldError(RefusedError):
    """Another loop holds the store-wide loop lock."""


@dataclass(frozen=True)
class Overrides:
    """Fields that replace those of every route in a run. None keeps the route's own."""

    model: str | None = None
    effort: str | None = None
    max_turns: int | None = None
    max_output_tokens: int | None = None

    def apply(self, routes: Mapping[str, Route] = DEFAULT_ROUTES) -> dict[str, Route]:
        changes = {name: value for name, value in vars(self).items() if value is not None}
        return {policy: route.model_copy(update=changes) for policy, route in routes.items()}


def check_provider_base(url: str) -> None:
    """Accept https, or http only to this machine, because the provider key goes to this URL."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018
    except ValueError:
        raise RefusedError(f"{url!r} is not a URL") from None
    if not host or parts.username or parts.password:
        raise RefusedError(f"{url!r} is not a plain host URL")
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and (_loopback(host) or host == bind_address()):
        return
    raise RefusedError(
        f"{url!r}: the provider key goes to this URL, so it must be https, or http to a "
        "loopback or the Docker bridge address"
    )


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def load_provider_key() -> None:
    """Take the provider key from the env file relay reads, unless the environment sets it."""
    if os.environ.get(PROVIDER_KEY_ENV):
        return
    try:
        path = os.environ.get("RELAY_ENV_FILE")
        found = env_file.read(Path(path) if path else env_file.default_path())
    except (env_file.EnvFileError, OSError, RuntimeError) as error:
        raise RefusedError(str(error)) from None
    if found.get(PROVIDER_KEY_ENV):
        os.environ[PROVIDER_KEY_ENV] = found[PROVIDER_KEY_ENV]


def refuse_unless_configured(
    routes: Mapping[str, Route] = DEFAULT_ROUTES, api_base: str | None = None
) -> None:
    """Refuse unless the provider key is set and the endpoint and every route are acceptable."""
    load_provider_key()
    if not os.environ.get(PROVIDER_KEY_ENV):
        raise RefusedError(
            f"{PROVIDER_KEY_ENV} is not set. Export it, or add a {PROVIDER_KEY_ENV}=... line "
            "to ~/.relay/env, a file with mode 600."
        )
    if api_base is not None:
        check_provider_base(api_base)
    catalog = load_catalog()
    for policy, route in routes.items():
        check_route(catalog, policy, route)


def refuse_unless_ready(
    records: Records,
    run_id: str,
    routes: Mapping[str, Route] = DEFAULT_ROUTES,
    api_base: str | None = None,
    scripted: bool = False,
) -> RunRecord:
    """The run, once Docker, the provider key, the endpoint, the routes, and the run's state
    are all in order; a scripted run needs no key, endpoint, or routes. Nothing has been built
    or changed by then."""
    if not available():
        raise RefusedError(
            "Docker is not available. Start Docker Desktop or the Docker daemon, then run this "
            "command again."
        )
    if not scripted:
        refuse_unless_configured(routes, api_base)
    record = records.run(run_id)
    if record.state is RunState.NEEDS_INPUT:
        heal(records, record, datetime.now(UTC))
    found = workability(records, record)
    if (found.waiting or found.damaged) and not found.workable:
        waiting = [question.question_id for question in found.waiting]
        broken = [question_id for _, question_id in found.damaged]
        parts = []
        if waiting:
            parts.append(f"waits for answers to: {', '.join(waiting)}")
        if broken:
            parts.append(f"cannot read: {', '.join(broken)}")
        said = "; ".join(parts)
        raise RefusedError(f"run {record.run_id} {said}")
    if not found.workable:
        wanted = ", ".join(state.value for state in CARRIED)
        raise RefusedError(
            f"run {record.run_id} is {record.state.value}; only {wanted} can be worked, "
            "or needs_input once its questions are answered"
        )
    return record


@contextlib.contextmanager
def _one_invocation(scratch: Scratch) -> Iterator[Invocation]:
    """One worker per store: a second one fails at once, because each seeds its limits
    from the evidence the other is still writing. What it yields proves the lock is held."""
    with scratch.worker_lock().open("ab") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefusedError(f"another worker is already working in {scratch.root}") from None
        held = Invocation(scratch.root)
        try:
            yield held
        finally:
            held.held = False
            fcntl.flock(file, fcntl.LOCK_UN)


def _now() -> datetime:
    return datetime.now(UTC)


def _no_loop_here(scratch: Scratch) -> bool:
    """Whether no controller loop holds `loop.lock` on this scratch directory right now."""
    with scratch.loop_lock().open("ab") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(file, fcntl.LOCK_UN)
    return True


@contextlib.contextmanager
def hold_store(
    lock: LoopLock,
    scratch: Scratch,
    clock: Callable[[], datetime],
    stopped: threading.Event,
    warn: Callable[[str], None],
    invocation: Invocation,
) -> Iterator[LoopLockHold]:
    """Hold the store's loop lock for the block; raises `StoreHeldError` when another loop has it.

    `invocation` proves the worker lock is held, which with no controller loop on `loop.lock`
    means no loop process is alive on this scratch directory, so a lock left by this host is
    taken at once.
    """
    notifier = FileNotifier(scratch.root)

    def notify(sentence: str, at: datetime) -> None:
        notifier.notify(Notice("", "", sentence, 1, at))

    exclusive = invocation.held and _no_loop_here(scratch)
    with holding(lock, clock, stopped, warn, notify, StoreHeldError, exclusive=exclusive) as hold:
        yield hold


class _MonthWatch:
    """Notes what stops the run after an attempt: `closed` hears of the month's limit, `held` of
    funds that attempts beside this one hold, and `short` of a disk that ran short under one."""

    def __init__(
        self,
        inner: Worker,
        closed: list[str],
        held: list[str] | None = None,
        short: list[str] | None = None,
    ) -> None:
        self._short = [] if short is None else short
        self._inner = inner
        self._closed = closed
        self._held = [] if held is None else held
        self.isolated = getattr(inner, "isolated", False)
        if isinstance(inner, Breaker):
            self.break_result = self._break_result
        if isinstance(inner, Reviewer):
            self.review = self._review

    @contextlib.contextmanager
    def _watched(self) -> Iterator[None]:
        try:
            yield
        except MonthClosedError as error:
            self._closed.append(str(error))
            raise AttemptHeldError(str(error)) from error
        except FundsHeldError as error:
            self._held.append(str(error))
            raise
        except OSError as error:
            if seen_short(error) is None:
                raise
            said = DISK_SHORT_ATTEMPT if unattributed(error) else DISK_FULL_ATTEMPT
            self._short.append(said)
            raise AttemptHeldError(said) from error

    def work(self, assignment: Assignment) -> TaskResult:
        with self._watched():
            return self._inner.work(assignment)

    def plan(self, assignment: Assignment) -> SplitPlan:
        planner = self._inner
        assert isinstance(planner, Planner)
        with self._watched():
            return planner.plan(assignment)

    def _review(self, assignment: Assignment) -> ReviewVerdict:
        reviewer = self._inner
        assert isinstance(reviewer, Reviewer)
        with self._watched():
            return reviewer.review(assignment)

    def _break_result(self, assignment: Assignment) -> BreakerReport:
        breaker = self._inner
        assert isinstance(breaker, Breaker)
        with self._watched():
            return breaker.break_result(assignment)


def work_run(
    records: Records,
    inputs: Inputs,
    scratch: Scratch,
    run_id: str,
    *,
    evidence: EvidenceStore,
    month_limit_usd: Decimal,
    routes: Mapping[str, Route] = DEFAULT_ROUTES,
    api_base: str | None = None,
    ignore_damaged_evidence: bool = False,
    identity: CommitIdentity = PLACEHOLDER,
    candidate_scan: CandidateScan | None = None,
    warn: Callable[[str], None] = _stderr,
    control: ControlRecords | None = None,
    loop_lock: LoopLock | None = None,
    script: Script | None = None,
    bundles: Bundles | None = None,
    notes: NoteRecords | None = None,
) -> RunRecord:
    """Work the run to a stop with every attempt and every check in a container.

    The task, run, and month limits count what the store's evidence says was already spent,
    so they hold across invocations. The evidence of attempts that were killed is finalised from
    their request journals, and local evidence the store lacks is uploaded, first. Evidence
    that cannot be read or uploaded refuses the run unless `ignore_damaged_evidence`. Only one
    invocation works a store at a time. `control` holds what the owner asked: a pause or a
    cancel is applied as `carry` applies it, and without it nothing is asked. `api_base` points
    the gateway at another provider endpoint; None means the real one. The containers, the
    network, and the gateway are gone when this returns or raises. With a `loop_lock` the run
    also holds the store-wide loop lock, so no loop on another machine works the store meanwhile.

    With a `script` every attempt plays it in place of a model: no gateway starts, no provider key
    is read, and the evidence records the attempts at zero cost.
    """
    record = refuse_unless_ready(records, run_id, routes, api_base, script is not None)
    if script is not None:
        problem = script_problem(inputs, evidence, record, script)
        if problem is not None:
            raise RefusedError(f"run {record.run_id}: {problem}")
        warn(STARTED)
    elif api_base is not None:
        warn(f"the provider key will be sent to {api_base}")
    month = datetime.now(UTC).strftime("%Y-%m")
    manifest = inputs.manifest(record.input_revision)
    evidence.ready()
    local = scratch.run_directory(record.run_id) / EVIDENCE_DIRECTORY
    with _one_invocation(scratch) as held, contextlib.ExitStack() as locks:
        hold = None
        if loop_lock is not None:
            hold = locks.enter_context(
                hold_store(loop_lock, scratch, _now, threading.Event(), warn, held)
            )
        recover_attempts(scratch, warn, held)
        behind = upload_missing(FileEvidence(scratch), evidence)
        spend = prior_spend(
            evidence,
            record.run_id,
            [task.id for task in manifest.tasks],
            month,
            warn,
            ignore_damaged_evidence,
            behind,
        )
        sandboxes = make_sandboxes(sandbox_labels(scratch.root))
        checks = inputs.input_file(record.input_revision, manifest.acceptance.checks_manifest)
        acceptance = AcceptanceManifest.model_validate(load_json(checks.read_text("utf-8")))
        try:
            sandboxes.ready(names_in(manifest, acceptance))
        except UnknownEnvironmentError as error:
            raise RefusedError(str(error)) from error
        closed: list[str] = []
        crowded: list[str] = []
        short: list[str] = []
        with contextlib.ExitStack() as serve:
            if script is not None:

                def make_worker(workspace: Workspace) -> Worker:
                    return ScriptedAttempts(script, workspace.commit_all, scratch, evidence)

            else:
                gateway = serve.enter_context(
                    serving(host=bind_address(), api_base=api_base, journal=AttemptJournals(local))
                )
                spend.seed(gateway)

                def make_worker(workspace: Workspace) -> Worker:
                    sdk = SdkWorker(
                        sandboxes,
                        gateway,
                        workspace.commit_all,
                        budget=manifest.budget,
                        execution=manifest.execution,
                        month_limit_usd=month_limit_usd,
                        evidence_dir=local,
                        evidence=evidence,
                        routes=routes,
                        month=month,
                        month_ends_attempt=True,
                        month_closed=lambda month: closed.append(month_closed_message(month)),
                        live=records.save_live,
                    )
                    return _MonthWatch(sdk, closed, crowded, short)

            result = carry(
                records,
                inputs,
                scratch,
                record.run_id,
                make_worker,
                runner=with_lean_cache(ContainerRunner(sandboxes), scratch.root / "lean"),
                dependencies=prepare_for(scratch.root, sandboxes, warn),
                identity=identity,
                candidate_scan=candidate_scan,
                evidence=evidence,
                control=control,
                pace=lambda _: bool(closed or crowded or short),
                bundles=bundles,
                notes=notes,
            )
        if short:
            warn(f"{short[0]}; nothing new starts, so free space and run again")
        if closed:
            warn(
                f"{closed[0]} (the limit is ${month_limit_usd}); nothing new starts, and a task it cut short is not failed"
            )
        if crowded:
            warn(f"{crowded[0]}; run it again once those attempts have ended")
        if hold is not None:
            hold.check(_now())
        return result

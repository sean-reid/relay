"""`relay loop`: one process per store that works every live run until it is stopped."""

import contextlib
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from decimal import Decimal

from relay_controller.autopublish import AutoPublisher
from relay_controller.candidate_scan import CandidateScan
from relay_controller.channels import Channel
from relay_controller.checks import CheckRunner
from relay_controller.container import SandboxError, available, bind_address, build_image
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps import prepare_for
from relay_controller.disk_episode import DiskEpisode
from relay_controller.environments import Sandboxes, container_sandboxes, names_in
from relay_controller.heartbeat_limits import START_LIMIT
from relay_controller.host_room import free_fraction, room_paths
from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_controller.idling import IDLE, NOT_RECORDED
from relay_controller.lean_cache import with_lean_cache
from relay_controller.lifebeat import LifeBeats
from relay_controller.loop import DEFAULT_INTERVAL, run_loop
from relay_controller.loop_main import stopping
from relay_controller.notices import FileNotifier
from relay_controller.orphans import Swept, remove_instance, sweep
from relay_controller.sandbox_labels import INSTANCE, STORE, sandbox_labels
from relay_controller.scripted import Script
from relay_controller.slot_ceiling import SlotCeiling
from relay_controller.worker import Worker
from relay_controller.workspace import Workspace
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.lifecycle import HostUpdate
from relay_domain.loading import load_json
from relay_domain.money import to_nanos
from relay_domain.routes import DEFAULT_ROUTES
from relay_domain.runs import RunRecord
from relay_gateway.serve import Serving, serving
from relay_publish.publish import refuse_option_like
from relay_store.backend import Backend
from relay_store.evidence import EVIDENCE_DIRECTORY, FileEvidence
from relay_store.loop_lock_hold import LoopLockHold
from relay_store.scratch import Scratch
from relay_worker.disk_hold import DiskHold
from relay_worker.evidence_sync import Behind, upload_missing
from relay_worker.host_update import host_update_of
from relay_worker.idle_exit import flushing, idle_exit, release_of, woke
from relay_worker.loop_drain import DRAIN_SECONDS, draining
from relay_worker.loop_holds import BeforeCarry, DockerHold, first_hold
from relay_worker.loop_start import StartBeats
from relay_worker.loop_sweep import PeriodicSweep
from relay_worker.loop_worker import LoopWorker
from relay_worker.models import Route
from relay_worker.month_hold import MonthHold, least_request
from relay_worker.provider_hold import ProviderHold, provider_probe
from relay_worker.recovery import recover_attempts
from relay_worker.release_hold import Read, ReleaseHold, read_release_parameter, running_releases
from relay_worker.request_journal import AttemptJournals
from relay_worker.run import (
    StoreHeldError,
    _one_invocation,
    hold_store,
    refuse_unless_configured,
)
from relay_worker.script_hold import ScriptHold
from relay_worker.scripted_attempts import STARTED
from relay_worker.sdk_worker import INTERRUPT_DRAIN_SECONDS
from relay_worker.spend import Seeding, tally
from relay_worker.standby import Standby

DEFAULT_CONCURRENT = 2
INTERRUPT_SECONDS = 10 * INTERRUPT_DRAIN_SECONDS
GATEWAY_DIED = 3
STORE_HELD = 11
WAKE_FAILED = 12
INTERRUPTED = 130
WATCHED = (HostUpdate.OK, HostUpdate.OS_FAILED)


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _now() -> datetime:
    return datetime.now(UTC)


def make_sandboxes(labels: dict[str, str]) -> Sandboxes:
    """Sandboxes whose containers and networks carry `labels`; images build when first needed."""
    return container_sandboxes(labels, build_image)


class _Gateway:
    """The loop's one gateway, started the first time Docker answers: its address comes from
    Docker, and it then serves until the process ends."""

    def __init__(
        self,
        stack: contextlib.ExitStack,
        scratch: Scratch,
        api_base: str | None,
        start: Callable[[Serving], Seeding],
        before_start: Callable[[], None] | None = None,
        on_rate_limit: Callable[[], None] | None = None,
    ) -> None:
        self._stack = stack
        self._on_rate_limit = on_rate_limit
        self._journals = AttemptJournals(
            lambda run_id: scratch.run_directory(run_id) / EVIDENCE_DIRECTORY
        )
        self._api_base = api_base
        self._seed = start
        self._before_start = before_start
        self._up: tuple[Serving, Seeding] | None = None
        self._handle: Serving | None = None
        self.failure: Exception | None = None

    def get(self) -> tuple[Serving, Seeding]:
        if self.failure is not None:
            raise self.failure
        if self._up is None:
            if self._before_start is not None:
                self._before_start()
                self._before_start = None
            try:
                self._handle = self._stack.enter_context(
                    serving(
                        host=bind_address(),
                        api_base=self._api_base,
                        journal=self._journals,
                        on_rate_limit=self._on_rate_limit,
                    )
                )
                self._up = (self._handle, self._seed(self._handle))
            except Exception as error:
                if self._handle is not None:
                    self.failure = error
                raise
        return self._up

    def month_spent(self, month: str, before_start: int) -> int:
        """The spend counted for `month`: the ledger's once the gateway is up, else `before_start`."""
        if self._up is None:
            return before_start
        return self._up[1].month_spent(month)

    def month_settled(self, month: str, before_start: int) -> int:
        """The spend settled for `month`: the ledger's once the gateway is up, else `before_start`."""
        if self._up is None:
            return before_start
        return self._up[1].month_settled(month)

    def close(self) -> None:
        """Stop serving now; the loop's exit would do it too."""
        self._stack.close()

    @property
    def started(self) -> bool:
        return self._up is not None

    @property
    def died(self) -> bool:
        if self.failure is not None:
            return True
        return self._up is not None and not self._up[0].alive()


class _Readiness:
    """What a run needs before an attempt can claim its lease: the gateway, and the images its
    environments name."""

    def __init__(self, backend: Backend, gateway: _Gateway | Standby, sandboxes: Sandboxes) -> None:
        self._backend = backend
        self._gateway = gateway
        self._sandboxes = sandboxes
        self._built: set[str] = set()

    def __call__(self, run: RunRecord) -> None:
        self._gateway.get()
        if run.input_revision in self._built:
            return
        inputs = self._backend.inputs
        manifest = inputs.manifest(run.input_revision)
        checks = inputs.input_file(run.input_revision, manifest.acceptance.checks_manifest)
        acceptance = AcceptanceManifest.model_validate(load_json(checks.read_text("utf-8")))
        self._sandboxes.ready(names_in(manifest, acceptance))
        self._built.add(run.input_revision)


def _lock_status(store_lock: LoopLockHold, clock: Callable[[], datetime]) -> int | None:
    """The status a lost store lock calls for, or None while it is still held."""
    return store_lock.status if store_lock.check(clock()) else None


def _sweep(labels: dict[str, str], warn: Callable[[str], None]) -> None:
    """Remove this store's containers and networks of every state; raises when Docker fails."""
    swept = sweep(labels[STORE], labels[INSTANCE], all_states=True)
    if swept.containers or swept.networks:
        warn(
            f"swept {swept.containers} containers and {swept.networks} networks "
            "left by an earlier process"
        )


def work_loop(
    backend: Backend,
    *,
    month_limit_usd: Decimal,
    routes: Mapping[str, Route] = DEFAULT_ROUTES,
    api_base: str | None = None,
    ignore_damaged_evidence: bool = False,
    identity: CommitIdentity = PLACEHOLDER,
    candidate_scan: CandidateScan | None = None,
    remote: str | None = None,
    once: bool = False,
    interval: float = DEFAULT_INTERVAL,
    clock: Callable[[], datetime] = _now,
    sleep: Callable[[float], None] | None = None,
    sandboxes: Sandboxes | None = None,
    runner: CheckRunner | None = None,
    warn: Callable[[str], None] = _say,
    channel: Channel | None = None,
    script: Script | None = None,
    exit_when_idle: float | None = None,
    min_uptime: float = 0.0,
    monotonic: Callable[[], float] = time.monotonic,
    drain_seconds: float = DRAIN_SECONDS,
    read_release: Read = read_release_parameter,
    running: Collection[str] | None = None,
    max_concurrent: int = DEFAULT_CONCURRENT,
) -> int:
    """Work the store's live runs until stopped; returns the exit status.

    Up to `max_concurrent` runs have an attempt going at once, each in a slot of its own, when
    the machine's memory, CPUs and free disk have room for what the runs' environments weigh;
    a step bigger than the machine runs alone. With one, the loop carries each run itself.

    Zero after a clean stop (the first Ctrl-C finishes the attempts in progress, for at most
    `drain_seconds`, then removes their containers and sets them aside as held, with their spend
    kept), 130 after an interrupt (SIGTERM, or a second Ctrl-C, cuts the attempts in progress
    and holds them as stopped by the host, which takes up to 30 seconds), and 3 when the
    gateway stopped serving, 4 after another loop took over the store's loop lock, 5 after
    that lock expired without a confirmed renewal, 11 when another loop already holds it at
    the start, and 12 when the lifecycle record could not be cleared at the start. A second
    worker on this scratch directory, or anything else that makes the start unsafe, raises.

    With `exit_when_idle` seconds the loop exits 10 after that long with nothing to do and
    nothing due within 20 minutes, no sooner than `min_uptime` seconds after it started: it
    uploads the evidence the store lacks, closes the publisher and the gateway, marks its
    heartbeat stopped for idleness, writes the lifecycle record's sleep, then a beat marked
    stopped, and gives up the store's loop lock last. When the sleep cannot be written it exits
    1 instead. Starting, in order: the store's worker lock; the store-wide loop lock, then the
    lifecycle record's wake, then a beat before each phase; a sweep of
    this store's leftover containers and networks; recovery of killed attempts' spend and the
    upload of local evidence; the evidence tallied, with damaged evidence refusing the start;
    the gateway, seeded, as soon as Docker answers; then the loop.

    With a `channel` the owner's phone is told what needs them, as the controller's loop does.
    Runs wait, with a notice, while Docker is away, while the provider is away or refuses the
    key, and while the month's limit is reached, which pauses the store until the next month.
    A short disk holds them too, and the phone hears once of each episode of it.
    With `exit_when_idle`, a worker whose release parameter (`read_release`, asked at most every five
    minutes) names another release than `running` stops carrying, finishes the attempts in
    progress and exits idle so the boot flow installs it, unless this boot's code update failed or
    its result is not known.
    `running` defaults to the names of the release installed on the host.

    Between cycles, at most every ten minutes, containers and networks left by dead attempts
    are swept.
    """
    refuse_option_like(remote)
    if script is None:
        refuse_unless_configured(routes, api_base)
        if api_base is not None:
            warn(f"the provider key will be sent to {api_base}")
    else:
        warn(STARTED)
    scratch, evidence = backend.scratch, backend.evidence
    evidence.ready()
    stopped = threading.Event()

    def pause(seconds: float) -> None:
        stopped.wait(seconds)

    publisher = AutoPublisher(backend, clock, sleep or time.sleep, remote)
    cut = threading.Event()
    began = monotonic()
    try:
        with (
            _one_invocation(scratch) as held,
            hold_store(backend.loop_lock, scratch, clock, stopped, warn, held) as store_lock,
            contextlib.ExitStack() as stack,
            stopping(stopped, (signal.SIGINT,)),
        ):
            lifebeats = LifeBeats(backend.lifecycle, clock, warn, release_of(os.environ))
            starting = StartBeats(scratch.root, clock, warn, lifebeats)
            if not woke(backend.lifecycle, clock, warn, sleep or pause):
                warn(
                    "loop: the lifecycle record could not be cleared, so the loop exits "
                    f"{WAKE_FAILED} to be started again"
                )
                return WAKE_FAILED
            host_update = host_update_of(os.environ, warn)
            starting("sweeping leftover containers")
            labels = sandbox_labels(scratch.root)
            drain = stack.enter_context(contextlib.ExitStack())
            drain.enter_context(
                draining(
                    stopped,
                    drain_seconds,
                    lambda: remove_instance(labels[STORE], labels[INSTANCE]),
                    warn,
                    cut,
                )
            )
            swept = True
            try:
                _sweep(labels, warn)
            except SandboxError as error:
                swept = False
                warn(f"Docker is not answering, so leftover containers were not swept: {error}")
            starting("recovering killed attempts", START_LIMIT)
            recover_attempts(scratch, warn, held)
            starting("uploading and counting evidence", START_LIMIT)
            behind: Behind = upload_missing(FileEvidence(scratch), evidence)
            month = clock().strftime("%Y-%m")
            totals = tally(evidence.read_every(), month, warn, ignore_damaged_evidence, behind)
            sandboxes = make_sandboxes(labels) if sandboxes is None else sandboxes
            deferred = None if swept else lambda: _sweep(labels, warn)
            ceiling = SlotCeiling(max_concurrent)
            gateway: _Gateway | Standby = (
                Standby(script, deferred)
                if script is not None
                else _Gateway(
                    stack,
                    scratch,
                    api_base,
                    lambda handle: Seeding(
                        handle, evidence, totals, month, warn, ignore_damaged_evidence
                    ),
                    deferred,
                    ceiling.limited,
                )
            )
            notifier = FileNotifier(scratch.root)
            docker_hold = DockerHold(
                notifier, available, _Readiness(backend, gateway, sandboxes), warn
            )
            month_hold = MonthHold(
                backend.control,
                notifier,
                notifier.path,
                to_nanos(month_limit_usd),
                0 if script is not None else least_request(routes),
                lambda stamp: gateway.month_settled(stamp, totals.months.get(stamp, 0)),
                warn,
            )
            provider_hold = (
                None
                if script is not None
                else ProviderHold(notifier, provider_probe(api_base), warn)
            )
            disk_episode = DiskEpisode(scratch.root, clock)
            disk_hold = DiskHold(
                notifier,
                lambda: free_fraction(*room_paths(scratch.root)),
                warn,
                disk_episode,
            )
            holds: list[BeforeCarry] = [month_hold, disk_hold, docker_hold]
            if provider_hold is not None:
                holds.insert(2, provider_hold)
            if script is not None:
                holds.insert(0, ScriptHold(backend.inputs, evidence, script, warn))
            names = running_releases(os.environ) if running is None else running
            if names and exit_when_idle is not None and host_update in WATCHED:
                holds.insert(0, ReleaseHold(notifier, read_release, names, warn))
            starting("starting the gateway")
            if available():
                gateway.get()
            month_hold.start(clock())
            sweeper = PeriodicSweep(
                lambda: sweep(labels[STORE], labels[INSTANCE], all_states=False),
                lambda: swept or gateway.started,
                warn,
                clock(),
            )

            def make_worker(workspace: Workspace) -> Worker:
                if isinstance(gateway, Standby):
                    return gateway.worker(workspace.commit_all, scratch, evidence, clock)
                return LoopWorker(
                    backend.records,
                    backend.inputs,
                    scratch,
                    sandboxes,
                    gateway.get,
                    workspace.commit_all,
                    month_limit_usd=month_limit_usd,
                    evidence=evidence,
                    routes=routes,
                    clock=clock,
                    month_closed=month_hold.refused,
                    month_soft=month_hold.soft_refused,
                    provider_failed=(
                        (lambda: None) if provider_hold is None else provider_hold.failed
                    ),
                    provider_limited=(
                        (lambda kind: None) if provider_hold is None else provider_hold.limited
                    ),
                    key_denied=(
                        (lambda run_id, now: False)
                        if provider_hold is None
                        else provider_hold.key_denied
                    ),
                    provider_served=(
                        (lambda: None) if provider_hold is None else provider_hold.served
                    ),
                    docker_failed=docker_hold.failed,
                    host_stopped=cut.is_set,
                    disk_full=disk_hold.attempt_failed,
                )

            def stop() -> bool:
                now = clock()
                if store_lock.check(now):
                    return True
                month_hold.tick(now)
                disk_hold.tick()
                sweeper(now)
                if gateway.died:
                    stopped.set()
                return stopped.is_set()

            idle = (
                None
                if exit_when_idle is None
                else idle_exit(
                    backend,
                    after=exit_when_idle,
                    min_uptime=min_uptime,
                    started=began,
                    month_limit_usd=month_limit_usd,
                    flush=flushing(
                        scratch,
                        evidence,
                        (
                            ("closing the publisher", publisher.close),
                            ("closing the gateway", gateway.close),
                        ),
                        warn,
                    ),
                    lock_lost=store_lock.check,
                    warn=warn,
                    host_update=host_update,
                    stopped=lifebeats.stopped,
                )
            )

            def cut_and_remove() -> Swept:
                cut.set()
                return remove_instance(labels[STORE], labels[INSTANCE])

            starting("first cycle")
            try:
                status = run_loop(
                    backend,
                    make_worker,
                    publisher=publisher,
                    clock=clock,
                    sleep=sleep or pause,
                    notifier=FileNotifier(scratch.root),
                    stop=stop,
                    runner=with_lean_cache(ContainerRunner(sandboxes), scratch.root / "lean")
                    if runner is None
                    else runner,
                    dependencies=prepare_for(scratch.root, sandboxes, warn)
                    if runner is None
                    else None,
                    candidate_scan=candidate_scan,
                    evidence=evidence,
                    identity=identity,
                    once=once,
                    interval=interval,
                    channel=channel,
                    before_carry=first_hold(*holds),
                    on_step_error=disk_hold.step_failed,
                    disk_short_since=disk_episode.began,
                    max_concurrent=max_concurrent,
                    slot_ceiling=lambda: ceiling.value,
                    on_interrupt=cut_and_remove,
                    interrupt_seconds=INTERRUPT_SECONDS,
                    idle=idle,
                    monotonic=monotonic,
                    on_beat=lifebeats,
                    release=release_of(os.environ),
                )
                # No attempt is left to cut, so the gateway's shutdown is not on the window.
                drain.close()
            finally:
                publisher.close()
            if status in (IDLE, NOT_RECORDED):
                return _lock_status(store_lock, clock) or status
            if store_lock.check(clock()) and store_lock.status is not None:
                return store_lock.status
            if gateway.died:
                reason = f": {gateway.failure}" if gateway.failure else ""
                warn(f"the gateway stopped serving{reason}; start the loop again")
                return GATEWAY_DIED
            return 0
    except StoreHeldError as error:
        warn(str(error))
        return STORE_HELD
    except KeyboardInterrupt:
        warn("interrupted; start the loop again to resume")
        return INTERRUPTED

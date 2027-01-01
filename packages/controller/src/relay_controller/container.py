"""Run untrusted commands in a locked-down container and take the results back safely."""

import contextlib
import copy
import dataclasses
import functools
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_controller import sandbox_tree, sandbox_usage
from relay_controller.container_start import (
    IMAGE_ID,
    SCRATCH_OVER,
    Finished,
    start,
)
from relay_controller.container_variables import (
    check_names,
    check_variables,
)
from relay_controller.deps_types import Installed
from relay_controller.dockerio import (
    SandboxError,
    available,
    build_image,
    docker,
    image_tag,
    remove,
)
from relay_controller.sandbox_cpu import cgroup_options, limit_cpus
from relay_controller.sandbox_labels import label_options
from relay_controller.sandbox_memory import MEMORY_KILLED, MemoryLimit, limit_now, shown
from relay_controller.sandbox_net import Gateway, bind_address, gateway
from relay_controller.sandbox_tree import Limits, RefusedError
from relay_controller.sandbox_usage import candidates, note, sampling
from relay_controller.scratch_watch import DiskShortError, ScratchWatch, Watched, watching
from relay_controller.work_copy import show
from relay_domain.acceptance import UNMOUNTABLE

__all__ = [
    "DockerSandbox",
    "Finished",
    "MemoryKilledError",
    "Mount",
    "OverfilledError",
    "RefusedError",
    "SandboxError",
    "SetupError",
    "SetupLimitError",
    "SetupOutageError",
    "SetupOverfilledError",
    "available",
    "bind_address",
    "build_image",
    "check_variables",
    "image_tag",
]

HOME = "/home/sandbox"
PATH = "/usr/local/bin:/usr/bin:/bin"
MAX_BYTES = 256 << 20
MAX_ENTRIES = 20_000
FILE_NAME = re.compile(r"[A-Za-z0-9._-]+")
RESOLVE = (
    'ex() { [ -f "$1" ] && [ $((0$(stat -L -c %a "$1") & 0111)) -ne 0 ]; };'
    ' case "$1" in */*) ex "$1"; exit;; esac; IFS=:;'
    ' for d in $PATH; do ex "$d/$1" && exit 0; done; exit 1'
)


SETUP_TAIL_BYTES = 2000
SETUP_TAIL_LINES = 6


# Docker does not always flag a container whose process the kernel killed for memory.
KILLED = 128 + 9
NO_SPACE = re.compile(r"No space left on device|ENOSPC|nospc")


class OverfilledError(RefusedError):
    """A container wrote more to its scratch space than it may: what ran in it is at fault."""


class SetupError(SandboxError):
    """The environment's setup did not finish in a tree: what it reads is wrong, or the image is."""


class MemoryKilledError(Exception):
    """The container of an attempt was killed by the memory limit; `status` is its exit status,
    and the text says which limit, and whether this machine lowered it."""

    def __init__(self, status: int | None, finished: Finished) -> None:
        limit = finished.limit
        said = (
            finished.killed()
            if finished.lowered_kill or limit is None
            else f"{MEMORY_KILLED} ({shown(limit.applied)})"
        )
        super().__init__(f"the agent was {said}")
        self.status = status
        self.lowered = finished.lowered_kill


class SetupOverfilledError(SetupError):
    """The setup wrote more to the tree than it may."""


class SetupLimitError(SetupError):
    """The setup was killed by a memory limit this machine had lowered: no fault of the tree."""


class SetupOutageError(SetupError):
    """The setup was killed or ran out of time, memory or space: the machine's, never what the tree holds."""


def _tail(log: Path) -> str:
    try:
        data = log.read_bytes()[-SETUP_TAIL_BYTES:]
    except OSError:
        return ""
    lines = data.decode(errors="replace").strip().splitlines()
    return " | ".join(line.strip() for line in lines[-SETUP_TAIL_LINES:])


@dataclass(frozen=True)
class Mount:
    source: Path
    target: str
    writable: bool

    def option(self) -> str:
        source = str(self.source.resolve())
        if UNMOUNTABLE & set(source):
            raise SandboxError(f"cannot mount {source!r}: the path holds a comma, quote or newline")
        mode = "" if self.writable else ",readonly"
        return f"type=bind,source={source},target={self.target}{mode}"


def _held(finished: Finished) -> Finished:
    """`finished`, unless the disk ran short under it: that is this machine's full disk, raised
    as the write that would have failed."""
    if finished.crowded:
        raise DiskShortError(f"no space left on device: {finished.crowded}", finished.unattributed)
    return finished


def _host_ids() -> tuple[int, int]:
    return os.getuid(), os.getgid()


def _user() -> str:
    """The host user and group the container runs as.

    A bind mount keeps the host owner on Linux, so the container writes what that user
    owns; Docker Desktop presents mounts as the host user as well. Root is refused rather
    than mapped, because that would mean opening the caller's directories to everyone.
    """
    uid, gid = _host_ids()
    if uid == 0:
        raise SandboxError("the controller runs as root; run it as an unprivileged user")
    return f"{uid}:{gid}"


def _environment(
    env: Mapping[str, str], extra: Mapping[str, str], declared: Mapping[str, str]
) -> dict[str, str]:
    check_names(env)
    return {"HOME": HOME, "PATH": PATH, **declared, **extra, **env}


class DockerSandbox:
    def __init__(
        self,
        image: str,
        *,
        memory: str = "2g",
        cpus: int = 1,
        tmp_size: str = "512m",
        home_size: str = "256m",
        pids_limit: int = 512,
        max_bytes: int = MAX_BYTES,
        max_entries: int = MAX_ENTRIES,
        max_log_bytes: int = 16 << 20,
        labels: Mapping[str, str] | None = None,
        variables: Mapping[str, str] | None = None,
        setup: Sequence[str] = (),
        setup_seconds: float = 600,
        discard: Sequence[str] = (),
    ) -> None:
        if image.startswith("-"):
            raise ValueError(f"{image!r} is not an image name")
        check_variables(variables or {})
        self._variables = dict(variables or {})
        self._setup = tuple(setup)
        self._setup_seconds = setup_seconds
        self._discard = tuple(discard)
        self._image = image
        self._memory = memory
        self._cpus = cpus
        self._tmp_size = tmp_size
        self._home_size = home_size
        self._pids = pids_limit
        self._limits = Limits(max_bytes, max_entries)
        self._max_log = max_log_bytes
        self._labels = dict(labels or {})
        self._inherited: tuple[str, ...] | None = None
        self._installed: Installed | None = None

    def with_dependencies(self, installed: Installed) -> "DockerSandbox":
        """A sandbox like this one that mounts `installed` read-only, puts its programs first on
        PATH and sets the variables its ecosystem names; containers it starts say which install
        they have at the top of their log."""
        found = copy.copy(self)
        found._installed = installed
        if installed.ecosystem.setup is not None:
            found._setup = installed.ecosystem.setup
        return found

    def _env(self, env: Mapping[str, str], extra: Mapping[str, str]) -> dict[str, str]:
        found = _environment(env, extra, self._variables)
        if self._installed is not None:
            eco = self._installed.ecosystem
            front = "".join(f"{eco.mount}/{name}:" for name in eco.path_dirs)
            found = {**found, **eco.variables, "PATH": f"{front}{found['PATH']}"}
            for each in self._installed.also:
                found.update(each.ecosystem.variables)
        return found

    def compile_inputs(self, env: Mapping[str, str]) -> dict[str, str]:
        """The variables a container given `env` starts with, and the digest of each install
        mounted in it."""
        found = self._env(env, {})
        if self._installed is not None:
            for each in (self._installed, *self._installed.also):
                found[f"mount:{each.ecosystem.mount}"] = each.dependency_digest
        return found

    def image_id(self) -> str | None:
        """The content id the image has now, which is what a container created now is made
        from; None when docker does not say."""
        try:
            found = docker("image", "inspect", "--format", "{{.Id}}", self._image).strip()
        except SandboxError:
            return None
        return found if IMAGE_ID.fullmatch(found) else None

    def _limit(self) -> MemoryLimit:
        """The memory a container started now gets: the environment's figure, or what the machine
        can give when that is less."""
        return limit_now(self._memory, docker)

    def settings(self) -> dict[str, object]:
        """Every setting of this sandbox that changes what a container does or what is taken
        back from it. The image is named by the content id each container reports. The CPU limit
        and the cgroup parent are left out: they change how fast a container runs, not what it
        does."""
        found: dict[str, object] = {
            "memory": self._limit().option,
            "tmp_size": self._tmp_size,
            "home_size": self._home_size,
            "pids_limit": self._pids,
            "max_bytes": self._limits.max_bytes,
            "max_entries": self._limits.max_entries,
            "max_log_bytes": self._max_log,
            "variables": dict(sorted(self._variables.items())),
            "setup": list(self._setup),
            "setup_seconds": self._setup_seconds,
            "discard": list(self._discard),
        }
        if self._installed is not None:
            found["dependencies"] = {"key": self._installed.key, "list": self._installed.digest}
            if self._installed.also:
                found["also"] = [[each.key, each.digest] for each in self._installed.also]
        return found

    def run(
        self,
        argv: Sequence[str],
        tree: Path,
        *,
        env: Mapping[str, str],
        files: Mapping[str, Path],
        out: Path,
        gateway_port: int | None,
        timeout_seconds: float,
        log: Path,
    ) -> int | None:
        """Run `argv` on a copy of `tree`, then apply what it changed back to `tree`.

        Returns the exit status, or None when the timeout killed the container. Raises
        SandboxError when docker fails, RefusedError, with `tree` as it was, when the
        container left something a tree may not hold or wrote more than it may, MemoryKilledError
        when the memory limit killed it, and OSError when the disk ran short under it. The tree
        is discardable after any exception.
        """
        finished = self.run_finished(
            argv,
            tree,
            env=env,
            files=files,
            out=out,
            gateway_port=gateway_port,
            timeout_seconds=timeout_seconds,
            log=log,
        )
        if finished.memory_killed:
            raise MemoryKilledError(finished.status, finished)
        return finished.status

    def run_finished(
        self,
        argv: Sequence[str],
        tree: Path,
        *,
        env: Mapping[str, str],
        files: Mapping[str, Path],
        out: Path,
        gateway_port: int | None,
        timeout_seconds: float,
        log: Path,
    ) -> Finished:
        """`run`, saying also whether the memory limit killed the container."""
        _user()
        mounts = [Mount(out, "/relay/out", True)]
        for name, source in files.items():
            if not FILE_NAME.fullmatch(name) or name in (".", ".."):
                raise ValueError(f"{name!r} is not a file name")
            mounts.append(Mount(source, f"/relay/in/{name}", False))
        extra = {"RELAY_IN": "/relay/in", "RELAY_OUT": "/relay/out"}
        environment = self._env(env, extra)
        with tempfile.TemporaryDirectory(prefix="relay-sandbox-") as scratch:
            copy = Path(scratch, "work")
            sandbox_tree.stage(tree, copy)
            mounts.append(Mount(copy, "/work", True))
            try:
                self.set_up(copy)
                show(copy, self._discard)
                with self.network(gateway_port) as net:
                    if net is not None:
                        environment["RELAY_GATEWAY_URL"] = net.url
                    finished = _held(
                        self._launch(
                            argv,
                            mounts,
                            environment,
                            net.network if net else "none",
                            timeout_seconds,
                            log,
                        )
                    )
                if finished.overfilled:
                    raise OverfilledError(finished.over_scratch())
                sandbox_tree.check_output(out, self._limits)
                sandbox_tree.merge(tree, copy, self._limits, self._discard)
            except RefusedError as error:
                error.finished = finished
                raise
            finally:
                show(None)
                with contextlib.suppress(OSError):
                    sandbox_tree.open_up(copy)
        return finished

    def set_up(self, tree: Path) -> None:
        """Run the environment's setup in `tree`, a disposable copy, with no network.

        Raises SetupError when it fails, times out or is killed. An environment
        with no setup does nothing.
        """
        if not self._setup:
            return
        _user()
        with tempfile.TemporaryDirectory(prefix="relay-setup-") as scratch:
            log = Path(scratch, "log")
            try:
                finished = _held(
                    self._launch(
                        self._setup,
                        [Mount(tree, "/work", True)],
                        self._env({}, {}),
                        "none",
                        self._setup_seconds,
                        log,
                    )
                )
            finally:
                with contextlib.suppress(OSError):
                    sandbox_tree.open_up(tree)
            if finished.status == 0 and not finished.overfilled:
                return
            tail = _tail(log)
            said = f": {tail}" if tail else ""
            if finished.overfilled:
                raise SetupOverfilledError(
                    f"{SCRATCH_OVER} during setup: {finished.overfilled}{said}"
                )
            outage = True
            if finished.status is None:
                why = f"timed out after {self._setup_seconds:g} seconds"
            elif finished.lowered_kill:
                raise SetupLimitError(f"setup {finished.killed()}")
            elif finished.memory_killed:
                why = finished.killed()
            elif finished.status == KILLED:
                why = "killed by signal 9"
            elif NO_SPACE.search(tail):
                why = "ran out of space"
            else:
                why = f"exited with status {finished.status}"
                outage = False
            message = f"setup {why}{said}"
            raise (SetupOutageError if outage else SetupError)(message)

    def run_in_place(
        self,
        argv: Sequence[str],
        tree: Path,
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        log: Path,
    ) -> Finished:
        """Run `argv` with `tree` itself mounted writable and no network.

        For a tree that is a disposable copy; nothing is checked or copied back, and the
        owner's permissions on it are restored afterwards so it can be removed.
        """
        _user()
        try:
            return _held(
                self._launch(
                    argv,
                    [Mount(tree, "/work", True)],
                    self._env(env, {}),
                    "none",
                    timeout_seconds,
                    log,
                )
            )
        finally:
            with contextlib.suppress(OSError):
                sandbox_tree.open_up(tree)

    def run_step(
        self,
        argv: Sequence[str],
        mounts: Sequence[Mount],
        env: Mapping[str, str],
        network: str,
        timeout_seconds: float,
        log: Path,
        watched: Watched | None = None,
    ) -> Finished:
        """One container of this image on `network` with exactly `mounts` and `env`, hardened
        like every sandbox: relay's own steps, which are not given the dependencies. `watched`
        sets what its writable mounts may hold; a disk that ran short is left to the caller."""
        if self._installed is not None:
            raise ValueError("relay's own steps run on a sandbox that has no install mounted")
        _user()
        return self._launch(
            argv,
            mounts,
            {"HOME": HOME, "PATH": PATH, **env},
            network,
            timeout_seconds,
            log,
            watched,
            plain=True,
        )

    def runnable(self, program: str, tree: Path) -> bool:
        """Whether `program` resolves to an executable file inside the container."""
        with tempfile.TemporaryDirectory(prefix="relay-resolve-") as scratch:
            finished = _held(
                self._launch(
                    ["sh", "-c", RESOLVE, "sh", program],
                    [Mount(tree, "/work", True)],
                    self._env({}, {}),
                    "none",
                    60,
                    Path(scratch, "log"),
                )
            )
        if finished.status not in (0, 1):
            raise SandboxError(f"could not look for {program}: status {finished.status}")
        return finished.status == 0

    @contextlib.contextmanager
    def network(self, port: int | None) -> Iterator[Gateway | None]:
        if port is None:
            yield None
        else:
            with gateway(self._image, port, labels=self._labels) as net:
                yield net

    def _image_variables(self) -> tuple[str, ...]:
        if self._inherited is None:
            found = docker("image", "inspect", "--format", "{{json .Config.Env}}", self._image)
            names = re.findall(r'"([A-Za-z_][A-Za-z0-9_]*)=', found)
            self._inherited = tuple(dict.fromkeys(names))
        return self._inherited

    def _launch(
        self,
        argv: Sequence[str],
        mounts: Sequence[Mount],
        env: Mapping[str, str],
        network: str,
        timeout_seconds: float,
        log: Path,
        watched: Watched | None = None,
        plain: bool = False,
    ) -> Finished:
        assert not (plain and self._installed is not None), "a plain step was given an install"
        if not argv or "=" in argv[0]:
            raise ValueError(f"{list(argv[:1])} cannot start a command")
        name = f"relay-run-{uuid.uuid4().hex[:12]}"
        scrub = [
            item
            for variable in (*self._image_variables(), "HOSTNAME")
            if variable not in env
            for item in ("-u", variable)
        ]
        creating = False
        failure: BaseException | None = None
        preface = b""
        if self._installed is not None and not plain:
            eco = self._installed.ecosystem
            mounts = [
                *mounts,
                Mount(self._installed.path, eco.mount, False),
                *(Mount(each.path, each.ecosystem.mount, False) for each in self._installed.also),
            ]
            preface = self._installed.lines().encode()

        def asked() -> None:
            nonlocal creating
            creating = True

        limit = self._limit()
        try:
            self._create(name, argv, mounts, env, network, scrub, asked, limit)
            creating = False
            kept: dict[str, Any] = {"preface": preface} if preface else {}
            writable = [(m.source.resolve(), m.target) for m in mounts if m.writable]
            watch = ScratchWatch(writable, self._limits, watched) if writable else None
            kill = functools.partial(docker, "kill", name, check=False)
            with self._sampled(name) as found:
                if watch is not None and found:
                    watch.follow(candidates(found, sandbox_usage.CGROUP_ROOT))
                with watching(watch, kill):
                    finished = start(name, timeout_seconds, log, self._max_log, **kept)
            if not isinstance(finished, Finished):
                return finished
            if watch is not None:
                finished = dataclasses.replace(
                    finished,
                    overfilled=watch.overfilled,
                    crowded=watch.crowded,
                    unattributed=watch.unattributed,
                )
            return dataclasses.replace(finished, limit=limit)
        except BaseException as error:
            failure = error
            raise
        finally:
            remove("rm", "--force", "--volumes", name, after=failure, creating=creating, run=docker)

    @contextlib.contextmanager
    def _sampled(self, name: str) -> Iterator[str]:
        """Read the container's cgroup while it runs, if docker names the container's id, and
        note what was read however the run ends. Yields that id, or nothing."""
        try:
            found = docker("inspect", "--format", "{{.Id}}", name, timeout=10).strip()
        except SandboxError:
            found = ""
        if not re.fullmatch(r"[0-9a-f]{64}", found):
            yield ""
            return
        with sampling(found) as sampler:
            try:
                yield found
            finally:
                note(sampler.usage)

    def _cpu_options(self) -> list[str]:
        """The CPU limit a container started now gets, none when the machine's count is unread."""
        limit = limit_cpus(self._cpus, docker)
        return [] if limit is None else ["--cpus", str(limit)]

    def _create(
        self,
        name: str,
        argv: Sequence[str],
        mounts: Sequence[Mount],
        env: Mapping[str, str],
        network: str,
        scrub: Sequence[str],
        asked: Callable[[], None] | None = None,
        limit: MemoryLimit | None = None,
    ) -> None:
        memory = (limit or self._limit()).option
        options = [
            *("--name", name),
            *label_options(self._labels),
            *("--user", _user(), "--workdir", "/work"),
            *("--network", network),
            *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
            *("--pids-limit", str(self._pids)),
            *("--memory", memory, "--memory-swap", memory),
            *self._cpu_options(),
            *cgroup_options(),
            *("--read-only", "--init"),
            *("--tmpfs", f"/tmp:rw,nosuid,nodev,exec,mode=1777,size={self._tmp_size}"),
            *("--tmpfs", f"{HOME}:rw,nosuid,nodev,exec,mode=1777,size={self._home_size}"),
        ]
        for mount in mounts:
            options += ["--mount", mount.option()]
        with tempfile.TemporaryDirectory(prefix="relay-env-") as scratch:
            file = Path(scratch, "env")
            file.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
            file.chmod(0o600)
            if asked is not None:
                asked()
            docker(
                "create",
                *options,
                *("--env-file", str(file)),
                *("--entrypoint", "env"),
                self._image,
                *scrub,
                "--",
                *argv,
            )

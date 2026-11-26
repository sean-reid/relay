"""Run untrusted commands in a locked-down container and take the results back safely."""

import contextlib
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller import sandbox_tree
from relay_controller.dockerio import SandboxError, available, build_image, docker, image_tag
from relay_controller.sandbox_net import Gateway, bind_address, gateway
from relay_controller.sandbox_tree import RefusedError

__all__ = [
    "DockerSandbox",
    "RefusedError",
    "SandboxError",
    "available",
    "bind_address",
    "build_image",
    "image_tag",
]

HOME = "/home/sandbox"
PATH = "/usr/local/bin:/usr/bin:/bin"
RESERVED = frozenset({"HOME", "PATH", "RELAY_IN", "RELAY_OUT", "RELAY_GATEWAY_URL", "HOSTNAME"})
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STARTED = ("running", "exited", "dead")


@dataclass(frozen=True)
class _Mount:
    source: Path
    target: str
    writable: bool

    def option(self) -> str:
        source = str(self.source.resolve())
        if "," in source:
            raise SandboxError(f"cannot mount {source}: the path holds a comma")
        mode = "" if self.writable else ",readonly"
        return f"type=bind,source={source},target={self.target}{mode}"


def _user() -> tuple[str, bool]:
    """The uid the container runs as, and whether the mounts need opening up for it.

    A bind mount keeps the host owner on Linux, so the container runs as the host user and
    can write what that user owns. Docker Desktop presents mounts as the host user as well.
    Root on the host is never mapped through: it runs as nobody and the mounts are opened.
    """
    uid, gid = os.getuid(), os.getgid()
    return (f"{uid}:{gid}", False) if uid != 0 else ("65534:65534", True)


def _environment(env: Mapping[str, str], extra: Mapping[str, str]) -> dict[str, str]:
    for name, value in env.items():
        if not NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not an environment variable name")
        if name in RESERVED:
            raise ValueError(f"{name} is set by the sandbox")
        if "\n" in value or "\0" in value:
            raise ValueError(f"the value of {name} holds a newline or a NUL")
    return {"HOME": HOME, "PATH": PATH, **extra, **env}


class DockerSandbox:
    def __init__(self, image: str, *, memory: str = "2g", pids_limit: int = 512) -> None:
        self._image = image
        self._memory = memory
        self._pids = pids_limit
        self._inherited: tuple[str, ...] | None = None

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
        SandboxError when docker fails and RefusedError, with `tree` as it was, when the
        container left something a tree may not hold.
        """
        mounts = [_Mount(out, "/relay/out", True)]
        for name, source in files.items():
            if not name or "/" in name or name in (".", ".."):
                raise ValueError(f"{name!r} is not a file name")
            mounts.append(_Mount(source, f"/relay/in/{name}", False))
        extra = {"RELAY_IN": "/relay/in", "RELAY_OUT": "/relay/out"}
        environment = _environment(env, extra)
        with tempfile.TemporaryDirectory(prefix="relay-sandbox-") as scratch:
            copy = Path(scratch, "work")
            sandbox_tree.stage(tree, copy)
            mounts.append(_Mount(copy, "/work", True))
            open_up = _user()[1]
            if open_up:
                _open(copy, out)
            with self._network(gateway_port) as net:
                if net is not None:
                    environment["RELAY_GATEWAY_URL"] = net.url
                status = self._launch(
                    argv,
                    mounts,
                    environment,
                    net.network if net else "none",
                    timeout_seconds,
                    log,
                )
            sandbox_tree.merge(tree, copy)
        sandbox_tree.check_output(out)
        return status

    def run_in_place(
        self,
        argv: Sequence[str],
        tree: Path,
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        log: Path,
    ) -> int | None:
        """Run `argv` with `tree` itself mounted writable and no network.

        For a tree that is a disposable export; nothing is checked or copied back.
        """
        if _user()[1]:
            _open(tree)
        return self._launch(
            argv,
            [_Mount(tree, "/work", True)],
            _environment(env, {}),
            "none",
            timeout_seconds,
            log,
        )

    @contextlib.contextmanager
    def _network(self, port: int | None) -> Iterator[Gateway | None]:
        if port is None:
            yield None
        else:
            with gateway(self._image, port) as net:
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
        mounts: Sequence[_Mount],
        env: Mapping[str, str],
        network: str,
        timeout_seconds: float,
        log: Path,
    ) -> int | None:
        if not argv or "=" in argv[0] or argv[0].startswith("-"):
            raise ValueError(f"{argv[:1]} cannot start a command")
        name = f"relay-run-{uuid.uuid4().hex[:12]}"
        scrub = [
            item
            for variable in (*self._image_variables(), "HOSTNAME")
            if variable not in env
            for item in ("-u", variable)
        ]
        try:
            self._create(name, argv, mounts, env, network, scrub)
            return self._start(name, timeout_seconds, log)
        finally:
            docker("rm", "--force", "--volumes", name, check=False)

    def _create(
        self,
        name: str,
        argv: Sequence[str],
        mounts: Sequence[_Mount],
        env: Mapping[str, str],
        network: str,
        scrub: Sequence[str],
    ) -> None:
        user = _user()[0]
        options = [
            *("--name", name, "--label", "relay.sandbox=1"),
            *("--user", user, "--workdir", "/work"),
            *("--network", network),
            *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
            *("--pids-limit", str(self._pids)),
            *("--memory", self._memory, "--memory-swap", self._memory),
            *("--read-only", "--init"),
            *("--tmpfs", "/tmp:rw,nosuid,nodev,exec,mode=1777,size=512m"),
            *("--tmpfs", f"{HOME}:rw,nosuid,nodev,exec,mode=1777,size=256m"),
        ]
        for mount in mounts:
            options += ["--mount", mount.option()]
        with tempfile.TemporaryDirectory(prefix="relay-env-") as scratch:
            file = Path(scratch, "env")
            file.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
            file.chmod(0o600)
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

    @staticmethod
    def _start(name: str, timeout_seconds: float, log: Path) -> int | None:
        with log.open("wb") as sink:
            try:
                client = subprocess.Popen(
                    ["docker", "start", "--attach", name],
                    stdin=subprocess.DEVNULL,
                    stdout=sink,
                    stderr=subprocess.STDOUT,
                )
            except OSError as error:
                raise SandboxError(f"docker start failed: {error}") from error
            timed_out = False
            try:
                client.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                docker("kill", name, check=False)
                client.wait(timeout=60)
            finally:
                if client.poll() is None:
                    docker("kill", name, check=False)
                    client.kill()
                    client.wait()
            sink.flush()
        state = docker(
            "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}} {{.State.Error}}", name
        ).split(maxsplit=2)
        if timed_out:
            return None
        if state[0] not in STARTED:
            detail = state[2].strip() if len(state) > 2 else state[0]
            raise SandboxError(f"the container did not start: {detail}")
        return int(state[1])


def _open(*directories: Path) -> None:
    for directory in directories:
        for root, names, files in os.walk(directory):
            for name in (*names, *files):
                path = Path(root, name)
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o777)
        directory.chmod(0o777)

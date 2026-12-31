"""Make one install: export the list with no network, fetch it through the proxy, check what came
against the lock on the host, install it with no network, and take its manifest. Every step is a
container of the environment's image; what is specific to a package manager is the ecosystem's."""

import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from relay_controller import deps_cache
from relay_controller.container import KILLED, NO_SPACE, DockerSandbox, Finished, Mount
from relay_controller.deps_proxy import Egress, serve
from relay_controller.deps_types import (
    FETCH_OUTAGE,
    FETCH_REFUSED,
    Chosen,
    DependencyError,
    DependencyLimitError,
    DependencyOutageError,
    DependencyTimeoutError,
    Ecosystem,
    FetchContext,
    Resolved,
    Step,
    guarded,
)
from relay_controller.sandbox_memory import MemoryUnreadableError
from relay_controller.sandbox_net import bind_address
from relay_controller.sandbox_tree import Limits
from relay_controller.scratch_watch import (
    DISK_RESERVE,
    MAX_FILES,
    MAX_INSTALLED_BYTES,
    DiskShortError,
    Watched,
)

EXPORT_SECONDS = 180
FETCH_SECONDS = 900
INSTALL_SECONDS = 900
PROBE_SECONDS = 120
MAX_FETCH_BYTES = 1 << 30
EXPORT_BYTES = 64 << 20
EXPORT_ENTRIES = 1000
POLL_SECONDS = 0.5
LOG_BYTES = 65536
FETCHED = "/relay/fetched"
PROGRAM = "relay-fetch:"


class Builder:
    def __init__(
        self,
        sandbox: DockerSandbox,
        ecosystem: Ecosystem,
        egress: Egress | None = None,
        platform: str = "",
        files: tuple[str, ...] = (),
    ) -> None:
        self._what = ", ".join(files) or ecosystem.name
        self._sandbox = sandbox
        self._eco = ecosystem
        self._egress = egress or Egress(hosts=ecosystem.hosts)
        self._platform = platform

    def _run(
        self,
        phase: str,
        step: Step,
        mounts: list[Mount],
        network: str,
        seconds: float,
        env: Mapping[str, str] | None = None,
        limits: tuple[Path, int, int] | None = None,
    ) -> tuple[Finished, str]:
        with tempfile.TemporaryDirectory(prefix="relay-deps-") as scratch:
            inbox = Path(scratch, "in")
            inbox.mkdir()
            for name, data in step.files.items():
                (inbox / name).write_bytes(data)
                (inbox / name).chmod(0o755 if name in step.executable else 0o644)
            log = Path(scratch, "log")
            try:
                finished = self._sandbox.run_step(
                    step.argv,
                    [Mount(inbox, "/relay/in", False), *mounts],
                    {**step.env, **(env or {})},
                    network,
                    seconds,
                    log,
                    Watched(
                        {}
                        if limits is None
                        else {limits[0].resolve(): Limits(limits[1], limits[2])},
                        DISK_RESERVE,
                        POLL_SECONDS,
                    ),
                )
            except MemoryUnreadableError as error:
                raise DependencyOutageError(f"{phase}: {error}") from error
            text = log.read_bytes()[-LOG_BYTES:].decode(errors="replace") if log.exists() else ""
        # A step that exited 0 was not stopped: the checks that follow it say what is too large.
        if finished.overfilled and finished.status != 0:
            raise DependencyError(f"{phase} was stopped: {finished.overfilled}")
        if finished.crowded and finished.status != 0:
            raise DependencyOutageError(f"{phase} was stopped: {finished.crowded}") from (
                DiskShortError(finished.crowded, finished.unattributed)
            )
        if finished.status is None:
            raise DependencyTimeoutError(
                f"{phase} timed out after {seconds:g} seconds", network=phase == "the fetch"
            )
        if finished.lowered_kill:
            raise DependencyLimitError(f"{phase} was {finished.killed()}")
        if finished.memory_killed:
            raise DependencyError(f"{phase} was {finished.killed()}")
        if finished.status != 0 and NO_SPACE.search(text):
            raise DependencyError(f"{phase} ran out of space on this machine's disk")
        if finished.status == KILLED:
            raise DependencyOutageError(f"{phase} was killed")
        return finished, text

    def resolved(self, chosen: Chosen) -> Resolved:
        """The list to install: read as it is, or exported by a container with no network."""
        if chosen.export is None:
            return guarded(self._what, lambda: self._eco.resolve(chosen, chosen.text or ""))
        with tempfile.TemporaryDirectory(prefix="relay-export-") as scratch:
            out = Path(scratch)
            finished, text = self._run(
                "reading the lock",
                chosen.export,
                [Mount(out, "/relay/out", True)],
                "none",
                EXPORT_SECONDS,
                limits=(out, EXPORT_BYTES, EXPORT_ENTRIES),
            )
            produced = out / "requirements.txt"
            size = produced.stat().st_size if produced.is_file() else 0
            if finished.overfilled or size > EXPORT_BYTES:
                why = finished.overfilled or f"the list is over {EXPORT_BYTES >> 20} MiB"
                raise DependencyError(f"{self._what} could not be read: {why}")
            if finished.status != 0 or not produced.is_file():
                tail = " | ".join(text.strip().splitlines()[-6:])
                raise DependencyError(f"{self._what} could not be read: {tail}")
            text = produced.read_text("utf-8")
            return guarded(self._what, lambda: self._eco.resolve(chosen, text))

    def _fetch(self, resolved: Resolved, fetched: Path) -> None:
        step = self._eco.fetch(resolved)
        egress = self._egress
        with (
            serve(egress, bind_address()) as running,
            self._sandbox.network(running.port) as net,
        ):
            assert net is not None
            env = {
                "HTTPS_PROXY": net.url,
                "https_proxy": net.url,
                "NO_PROXY": "",
                "no_proxy": "",
                **egress.extra_env,
            }
            mounts = [Mount(fetched, FETCHED, True)]
            mounts += [
                Mount(src, f"/relay/egress/{name}", False) for name, src in egress.files.items()
            ]
            finished, text = self._run(
                "the fetch",
                step,
                mounts,
                net.network,
                FETCH_SECONDS,
                env,
                (fetched, MAX_FETCH_BYTES, MAX_FILES),
            )
            if finished.status in (FETCH_REFUSED, FETCH_OUTAGE):
                line = next((x for x in text.splitlines() if x.startswith(PROGRAM)), text.strip())
                said = line.removeprefix(PROGRAM).strip()
                if finished.status == FETCH_REFUSED:
                    raise DependencyError(said.removeprefix("refused").strip() or said)
                raise DependencyOutageError(said, network=True)
            if finished.status != 0:
                context = FetchContext(
                    running.tally.refused,
                    self._platform,
                    self._eco.hosts,
                    {**step.env, **env},
                    lambda probe: self._run(
                        "the registry check", probe, mounts, net.network, PROBE_SECONDS, env
                    )[1],
                )
                self._eco.fetch_failed(text, context)
        total, count = 0, 0
        for item in fetched.rglob("*"):
            if item.is_symlink() or not (item.is_file() or item.is_dir()):
                raise DependencyError(f"the download holds {item.name}, which is not a plain file")
            count += 1
            total += item.stat().st_size if item.is_file() else 0
        if count > MAX_FILES:
            raise DependencyError(f"the download holds {count} files; the limit is {MAX_FILES}")
        if total > MAX_FETCH_BYTES:
            raise DependencyError(
                f"the download is over the {MAX_FETCH_BYTES >> 20} MiB limit: "
                f"{self._eco.oversize(fetched, total)}"
            )

    def _install(self, resolved: Resolved, fetched: Path, tree: Path) -> None:
        step = self._eco.install(resolved)
        mounts = [Mount(fetched, FETCHED, False), Mount(tree, self._eco.mount, True)]
        finished, text = self._run(
            "the install",
            step,
            mounts,
            "none",
            INSTALL_SECONDS,
            limits=(tree, MAX_INSTALLED_BYTES, MAX_FILES),
        )
        if finished.status != 0:
            self._eco.install_failed(text)

    def build(self, chosen: Chosen, work: Path) -> dict[str, Any]:
        """Build in `work` and return what the manifest records besides its files."""
        resolved = self.resolved(chosen)
        if resolved.count == 0:
            return {"empty": True, "digest": resolved.digest, "count": 0, "bytes": 0}
        fetched, tree = work / "fetched", work / deps_cache.TREE
        fetched.mkdir()
        tree.mkdir()
        if self._eco.reuse is not None:
            guarded("the kept browsers", lambda: self._eco.reuse(resolved, fetched))  # type: ignore[misc]
        self._fetch(resolved, fetched)
        count = guarded(
            f"the packages downloaded for {self._what}",
            lambda: self._eco.verify(resolved, fetched),
        )
        self._install(resolved, fetched, tree)
        if self._eco.accept is not None:
            guarded("the browsers downloaded", lambda: self._eco.accept(resolved, fetched))  # type: ignore[misc]
        found = deps_cache.describe(tree)
        size = sum(item[1] for item in found.values() if item[0] == "f")
        if size > MAX_INSTALLED_BYTES or len(found) > MAX_FILES:
            raise DependencyError(
                f"the install is over the limit of {MAX_INSTALLED_BYTES >> 20} MiB or "
                f"{MAX_FILES} files ({len(found)} files): {self._eco.oversize(fetched, size)}"
            )
        shutil.rmtree(fetched)
        return {
            "empty": False,
            "digest": resolved.digest,
            "count": count,
            "bytes": size,
            "files": found,
        }

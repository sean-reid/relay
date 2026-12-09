"""Make one install: export the list with no network, fetch it through the proxy, install it
with no network, and take its manifest. Every step is a container of the environment's image."""

import hashlib
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NoReturn

from relay_controller import deps_cache
from relay_controller.container import KILLED, NO_SPACE, DockerSandbox, Finished, Mount
from relay_controller.deps_proxy import Egress, serve
from relay_controller.deps_types import (
    Chosen,
    DependencyError,
    DependencyOutageError,
    Ecosystem,
    Resolved,
    Step,
)
from relay_controller.sandbox_net import bind_address

EXPORT_SECONDS = 180
FETCH_SECONDS = 900
INSTALL_SECONDS = 900
MAX_WHEEL_BYTES = 1 << 30
MAX_INSTALLED_BYTES = 3 << 29
MAX_FILES = 150_000
LOG_BYTES = 65536
OUTAGE = re.compile(
    r"Connection(?:Error| refused| reset| aborted)|Max retries exceeded|timed out|"
    r"Temporary failure|Name or service not known|Read timed out|HTTP error 5\d\d|"
    r"\b50[0234]\b|ProxyError|Network is unreachable|RemoteDisconnected",
    re.IGNORECASE,
)
MISMATCH = re.compile(r"DO NOT MATCH THE HASHES")
MISMATCHED = re.compile(r"^\s+(\S+==\S+) from ", re.MULTILINE)
NO_WHEEL = re.compile(r"No matching distribution found for (\S+)")
NEEDS = re.compile(r"Requires-Python|requires a different Python|python_requires", re.IGNORECASE)
CONFLICT = re.compile(r"ResolutionImpossible|conflict|incompatible", re.IGNORECASE)
INDEX_URL = "https://pypi.org/simple"
PAGE = (
    "import os, ssl, sys, urllib.error, urllib.request as r\n"
    "context = ssl.create_default_context(cafile=os.environ.get('PIP_CERT'))\n"
    "try:\n"
    "    print(r.urlopen(sys.argv[1], timeout=30, context=context).status)\n"
    "except urllib.error.HTTPError as error:\n"
    "    print(error.code)\n"
    "except Exception:\n"
    "    print(0)\n"
)
UNPINNED = re.compile(r"Hashes are required|must have their versions pinned|not pinned")


def _tail(text: str, lines: int = 6) -> str:
    kept = [line.strip() for line in text.strip().splitlines() if line.strip()][-lines:]
    return " | ".join(kept)


def _largest(wheels: Path, count: int = 3) -> str:
    found = sorted(
        ((item.stat().st_size, item.name) for item in wheels.glob("*.whl")), reverse=True
    )
    return ", ".join(f"{name} ({size / 1e6:.0f} MB)" for size, name in found[:count])


class Builder:
    def __init__(
        self,
        sandbox: DockerSandbox,
        ecosystem: Ecosystem,
        egress: Egress | None = None,
        platform: str = "",
    ) -> None:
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
    ) -> tuple[Finished, str]:
        with tempfile.TemporaryDirectory(prefix="relay-deps-") as scratch:
            inbox = Path(scratch, "in")
            inbox.mkdir()
            for name, data in step.files.items():
                (inbox / name).write_bytes(data)
            log = Path(scratch, "log")
            finished = self._sandbox.run_step(
                step.argv,
                [Mount(inbox, "/relay/in", False), *mounts],
                {**step.env, **(env or {})},
                network,
                seconds,
                log,
            )
            text = log.read_bytes()[-LOG_BYTES:].decode(errors="replace") if log.exists() else ""
        if finished.status is None:
            raise DependencyOutageError(f"{phase} timed out after {seconds:g} seconds")
        if finished.oom_killed or finished.status == KILLED:
            raise DependencyOutageError(f"{phase} was killed by the memory limit")
        if finished.status != 0 and NO_SPACE.search(text):
            raise DependencyOutageError(f"{phase} ran out of space")
        return finished, text

    def resolved(self, chosen: Chosen) -> Resolved:
        """The list to install: read as it is, or exported by a container with no network."""
        if chosen.export is None:
            return self._eco.resolve(chosen, chosen.text or "")
        with tempfile.TemporaryDirectory(prefix="relay-export-") as scratch:
            out = Path(scratch)
            finished, text = self._run(
                "reading the lock",
                chosen.export,
                [Mount(out, "/relay/out", True)],
                "none",
                EXPORT_SECONDS,
            )
            produced = out / "requirements.txt"
            if finished.status != 0 or not produced.is_file():
                raise DependencyError(f"the lock could not be read: {_tail(text)}")
            return self._eco.resolve(chosen, produced.read_text("utf-8"))

    def _listed(self, name: str, mounts: list[Mount], network: str, env: Mapping[str, str]) -> int:
        """The status the registry gives for the page of `name`, as the fetch container sees it
        through the proxy; 0 when no answer came. pip does not tell an error page from a package
        with no files."""
        url = self._egress.extra_env.get("PIP_INDEX_URL", INDEX_URL)
        step = Step(("python", "-c", PAGE, f"{url.rstrip('/')}/{name.split('==')[0]}/"))
        _, text = self._run("the registry check", step, mounts, network, 120, env)
        found = text.strip().splitlines()
        return int(found[-1]) if found and found[-1].isdigit() else 0

    def _fetch_failed(
        self, text: str, refused: list[str], listed: Callable[[str], int]
    ) -> NoReturn:
        where = f" for {self._platform}" if self._platform else ""
        if refused:
            raise DependencyError(
                f"a download was refused: {refused[0]} is not one of {', '.join(self._eco.hosts)}"
            )
        if MISMATCH.search(text):
            names = ", ".join(dict.fromkeys(MISMATCHED.findall(text))) or "a package"
            raise DependencyError(f"the download does not match the hash in the lock: {names}")
        if NEEDS.search(text) and NO_WHEEL.search(text):
            name = NO_WHEEL.search(text)
            raise DependencyError(
                f"{name.group(1) if name else 'a package'} needs another Python version"
            )
        if OUTAGE.search(text):
            raise DependencyOutageError(f"the registry could not be reached: {_tail(text)}")
        found = NO_WHEEL.search(text)
        if found is not None:
            status = listed(found.group(1))
            if status == 404:
                raise DependencyError(f"{found.group(1)} is not on the registry")
            if status != 200:
                raise DependencyOutageError(f"the registry answered {status or 'nothing'}")
            raise DependencyError(
                f"{found.group(1)} has no wheel{where}; relay installs wheels only"
            )
        raise DependencyError(f"the fetch failed: {_tail(text)}")

    def _fetch(self, resolved: Resolved, wheels: Path) -> None:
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
            mounts = [Mount(wheels, "/relay/wheels", True)]
            mounts += [
                Mount(src, f"/relay/egress/{name}", False) for name, src in egress.files.items()
            ]
            finished, text = self._run("the fetch", step, mounts, net.network, FETCH_SECONDS, env)
            if finished.status != 0:
                self._fetch_failed(
                    text,
                    running.tally.refused,
                    lambda name: self._listed(name, mounts, net.network, env),
                )
        total = sum(item.stat().st_size for item in wheels.iterdir())
        if total > MAX_WHEEL_BYTES:
            raise DependencyError(
                f"the packages come to {total / 1e6:.0f} MB, over the {MAX_WHEEL_BYTES >> 20} MiB "
                f"limit; the largest are {_largest(wheels)}"
            )

    def _check_wheels(self, resolved: Resolved, wheels: Path) -> None:
        allowed = set(re.findall(r"sha256:([0-9a-f]{64})", resolved.text))
        for wheel in sorted(wheels.iterdir()):
            digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
            if digest not in allowed:
                raise DependencyError(f"{wheel.name} does not match any hash in the lock")

    def _install(self, resolved: Resolved, wheels: Path, tree: Path) -> None:
        step = self._eco.install(resolved)
        mounts = [Mount(wheels, "/relay/wheels", False), Mount(tree, self._eco.mount, True)]
        finished, text = self._run("the install", step, mounts, "none", INSTALL_SECONDS)
        if finished.status == 0:
            return
        if UNPINNED.search(text):
            raise DependencyError(
                f"the lock does not cover everything a package needs: {_tail(text)}"
            )
        if CONFLICT.search(text):
            raise DependencyError(
                f"the packages conflict, or conflict with the pytest relay adds when the lock "
                f"has none: {_tail(text)}"
            )
        raise DependencyError(f"the install failed: {_tail(text)}")

    def build(self, chosen: Chosen, work: Path) -> dict[str, Any]:
        """Build in `work` and return what the manifest records besides its files."""
        resolved = self.resolved(chosen)
        if resolved.count == 0:
            return {"empty": True, "digest": resolved.digest, "count": 0, "bytes": 0}
        wheels, tree = work / "wheels", work / deps_cache.TREE
        wheels.mkdir()
        tree.mkdir()
        self._fetch(resolved, wheels)
        self._check_wheels(resolved, wheels)
        self._install(resolved, wheels, tree)
        found = deps_cache.describe(tree)
        size = sum(item[1] for item in found.values() if item[0] == "f")
        if size > MAX_INSTALLED_BYTES or len(found) > MAX_FILES:
            raise DependencyError(
                f"the install is {size / 1e6:.0f} MB in {len(found)} files, over the limit of "
                f"{MAX_INSTALLED_BYTES >> 20} MiB; the largest packages are {_largest(wheels)}"
            )
        shutil.rmtree(wheels)
        return {
            "empty": False,
            "digest": resolved.digest,
            "count": resolved.count,
            "bytes": size,
            "files": found,
        }

"""The Node image through its real sandbox, and a toy project whose npm cache is fetched on the host."""

import fcntl
import functools
import hashlib
import os
import pwd
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest
from box_support import copy_of, sandbox_for
from box_support import run as run

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import image_tag
from relay_controller.environments import ENVIRONMENTS

NODE = "node@26"
TOY = Path(__file__).parent / "node_toy"
HELD_OUT = TOY / "heldout"
PLATFORMS = (("linux", "arm64"), ("linux", "x64"))


def cache_root() -> Path:
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return home / ".cache" / "relay-tests" / "node-toy"


def fetch_cache(target: Path) -> None:
    """Fill `target` with the toy's locked packages for the sandbox's platforms, checked by npm
    against the lockfile's integrity values."""
    npm = shutil.which("npm")
    if npm is None:
        raise RuntimeError("npm is not on PATH")
    with tempfile.TemporaryDirectory() as work:
        project = Path(work) / "project"
        project.mkdir()
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(TOY / "tree" / name, project / name)
        for system, cpu in PLATFORMS:
            subprocess.run(
                [
                    npm,
                    "ci",
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    f"--cache={target}",
                    f"--logs-dir={work}/logs",
                    f"--os={system}",
                    f"--cpu={cpu}",
                    "--libc=glibc",
                ],
                cwd=project,
                check=True,
                capture_output=True,
                text=True,
                timeout=900,
            )


@functools.cache
def toy_cache() -> Path:
    """The toy's npm cache in a per-user directory named by the lockfile's hash, fetched once and
    shared by every session that has the same lockfile."""
    digest = hashlib.sha256((TOY / "tree" / "package-lock.json").read_bytes()).hexdigest()[:16]
    root = cache_root()
    root.mkdir(parents=True, exist_ok=True)
    final = root / digest
    with (root / f"{digest}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if final.is_dir():
            return final
        partial = root / f"{digest}.partial"
        shutil.rmtree(partial, ignore_errors=True)
        try:
            fetch_cache(partial)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            shutil.rmtree(partial, ignore_errors=True)
            detail = getattr(error, "stderr", "") or str(error)
            reason = f"the toy's npm packages could not be fetched: {detail.strip()[-400:]}"
            if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        partial.rename(final)
    return final


def toy_source() -> Path:
    """The toy project's tree with its fetched cache linked in as .npm-cache."""
    link = TOY / "tree" / ".npm-cache"
    target = toy_cache()
    if link.is_symlink() and link.resolve() == target.resolve():
        return TOY / "tree"
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        shutil.rmtree(link)
    link.symlink_to(target, target_is_directory=True)
    return TOY / "tree"


@pytest.fixture(scope="module")
def node_box() -> DockerSandbox:
    return sandbox_for(NODE)


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy project: vitest, zod, esbuild and typescript, installed from its cache."""
    return copy_of(toy_source(), tmp_path)


def limited_box(max_entries: int = 20_000, setup: tuple[str, ...] | None = None) -> DockerSandbox:
    """The node environment's sandbox with a smaller limit on the entries an attempt may add."""
    spec = ENVIRONMENTS[NODE]
    return DockerSandbox(
        image_tag(spec.image_dir / "Dockerfile", spec.image_name),
        memory=spec.memory,
        tmp_size=spec.tmp_size,
        home_size=spec.home_size,
        variables=spec.env,
        setup=spec.setup if setup is None else setup,
        setup_seconds=spec.setup_seconds,
        discard=spec.discard,
        max_entries=max_entries,
    )


def digest_of(root: Path) -> dict[str, str]:
    """Every path under `root` with its type, mode and a hash of its content."""
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[relative] = f"link {os.readlink(path)}"
        elif path.is_file():
            mode = stat.S_IMODE(path.stat().st_mode)
            found[relative] = f"{mode:o} {hashlib.sha256(path.read_bytes()).hexdigest()}"
        else:
            found[relative] = "dir"
    return found

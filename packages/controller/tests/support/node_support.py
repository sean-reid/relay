"""The Node image through its real sandbox, and test projects (the toy, the Worker) whose npm
caches are fetched on the host."""

import atexit
import fcntl
import functools
import hashlib
import json
import os
import pwd
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import NoReturn

import pytest
from box_support import copy_of, sandbox_for
from box_support import run as run

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import image_tag
from relay_controller.environments import ENVIRONMENTS

NODE = "node@26"
TOY = Path(__file__).parent / "node_toy"
WORKER = Path(__file__).parent / "node_worker"
HELD_OUT = TOY / "heldout"
PLATFORMS = (("linux", "arm64"), ("linux", "x64"))
FORMAT = "1"
MIN_NPM = (10, 4)
failures: dict[Path, str] = {}


def give_up(reason: str, project: Path = TOY) -> NoReturn:
    """Skip, or fail when the run requires Docker, and remember why so no later test of that
    project refetches."""
    failures[project] = reason
    if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def cache_root() -> Path:
    """RELAY_TEST_CACHE, else ~/.cache/relay-tests by the account's home, else the temp dir."""
    explicit = os.environ.get("RELAY_TEST_CACHE")
    if explicit:
        return Path(explicit)
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache" / "relay-tests"
    except KeyError:
        return Path(tempfile.gettempdir()) / "relay-tests"


def cache_key(project: Path = TOY) -> str:
    lock = (project / "tree" / "package-lock.json").read_bytes()
    parts = [FORMAT, repr(PLATFORMS)]
    return hashlib.sha256(b"\0".join([lock, *(part.encode() for part in parts)])).hexdigest()[:16]


def npm_version(npm: str) -> tuple[int, ...]:
    out = subprocess.run([npm, "--version"], check=True, capture_output=True, text=True, timeout=60)
    return tuple(int(part) for part in out.stdout.strip().split(".")[:2])


def native_tarballs(project: Path = TOY) -> list[str]:
    """The registry URLs of the lockfile's packages built for the sandbox's platforms."""
    lock = json.loads((project / "tree" / "package-lock.json").read_text())
    cpus = {cpu for _, cpu in PLATFORMS}
    found = []
    for entry in lock["packages"].values():
        native = set(entry.get("os", [])) == {"linux"} and set(entry.get("cpu", [])) <= cpus
        if native and "musl" not in entry.get("libc", []):
            found.append(entry["resolved"])
    return found


def missing_tarballs(cache: Path, project: Path = TOY) -> list[str]:
    indexed = b"".join(
        path.read_bytes() for path in (cache / "_cacache" / "index-v5").rglob("*") if path.is_file()
    )
    return [url for url in native_tarballs(project) if url.encode() not in indexed]


def fetch_cache(target: Path, project_dir: Path = TOY) -> None:
    """Fill `target` with the project's locked packages for the sandbox's platforms, checked by npm
    against the lockfile's integrity values."""
    npm = shutil.which("npm")
    if npm is None:
        raise RuntimeError("npm is not on PATH")
    if npm_version(npm) < MIN_NPM:
        raise RuntimeError(
            f"npm {'.'.join(map(str, MIN_NPM))} or newer is needed for --os and --cpu"
        )
    with tempfile.TemporaryDirectory() as work:
        project = Path(work) / "project"
        project.mkdir()
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(project_dir / "tree" / name, project / name)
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
    missing = missing_tarballs(target, project_dir)
    if missing:
        raise RuntimeError(f"the fetched cache lacks {', '.join(missing[:3])}")


@functools.cache
def toy_cache(project: Path = TOY) -> Path:
    """The project's npm cache in a per-user directory named by the lockfile, platforms and format,
    fetched once and shared by every session with the same key."""
    if project in failures:
        give_up(failures[project], project)
    name = project.name.replace("_", "-")
    try:
        key = cache_key(project)
    except OSError as error:
        give_up(f"the {name} lockfile cannot be read: {error}", project)
    try:
        root = cache_root() / name
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        root = Path(tempfile.gettempdir()) / "relay-tests" / name
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            give_up(f"the {name} npm cache has no directory to live in: {error}", project)
    final = root / key
    with (root / f"{key}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if final.is_dir():
            return final
        partial = root / f"{key}.partial"
        shutil.rmtree(partial, ignore_errors=True)
        try:
            fetch_cache(partial, project)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            shutil.rmtree(partial, ignore_errors=True)
            detail = getattr(error, "stderr", "") or str(error)
            give_up(
                f"the {name} npm packages could not be fetched: {detail.strip()[-400:]}", project
            )
        partial.rename(final)
    return final


@functools.cache
def toy_source(project: Path = TOY) -> Path:
    """A private copy of the project with the fetched cache linked in as .npm-cache."""
    cache = toy_cache(project)
    root = Path(tempfile.mkdtemp(prefix="relay-node-toy-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    tree = root / "tree"
    shutil.copytree(project / "tree", tree, ignore=shutil.ignore_patterns(".npm-cache"))
    (tree / ".npm-cache").symlink_to(cache, target_is_directory=True)
    return tree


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

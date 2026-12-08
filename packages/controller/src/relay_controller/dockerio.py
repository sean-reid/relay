"""The docker command line as the trusted side uses it, and the image the sandboxes run."""

import hashlib
import re
import shlex
import subprocess
import time
from enum import Enum
from pathlib import Path

IMAGES = Path(__file__).resolve().parents[4] / "images"
DOCKERFILE = IMAGES / "python" / "Dockerfile"
IMAGE_NAME = "relay-python"
COPY = re.compile(r"^\s*COPY\s+(.+)$", re.MULTILINE)
BUILD_TIMEOUT_SECONDS = 1800
PROBE_SECONDS = 10
AVAILABLE_SECONDS = 30
SETTLE_SECONDS = 2.0
SETTLE_STEP = 0.2
UNREACHABLE = re.compile(r"Cannot connect to the Docker daemon|failed to connect to the docker API")


class Daemon(Enum):
    """What a probe found: the daemon clearly down (the client could not connect, or there is no
    client), or not down, which includes one too slow to answer."""

    DOWN = "down"
    UP = "up"


class SandboxError(Exception):
    """Docker itself failed: the candidate is not at fault. `daemon` is what a probe right after
    the failure found, and None when none was made."""

    def __init__(self, message: str = "", *, daemon: Daemon | None = None) -> None:
        super().__init__(message)
        self.daemon = daemon


def probe_daemon() -> Daemon:
    """Ask `docker info`. Only a client that exits non-zero because it could not connect, or a
    missing client, is DOWN; a probe that times out or fails otherwise is not."""
    try:
        done = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=PROBE_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return Daemon.DOWN
    except (OSError, subprocess.TimeoutExpired):
        return Daemon.UP
    down = done.returncode != 0 and UNREACHABLE.search(done.stderr) is not None
    return Daemon.DOWN if down else Daemon.UP


def docker(*args: str, check: bool = True, timeout: float | None = 120) -> str:
    try:
        done = subprocess.run(
            ["docker", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError(f"docker {args[0]} failed: {error}", daemon=_probed(args)) from error
    if check and done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        raise SandboxError(
            f"docker {args[0]} failed: {lines[-1] if lines else done.returncode}",
            daemon=_probed(args),
        )
    return done.stdout


def remove(*command: str, interrupted: bool = False) -> None:
    """Run a removal whose result does not matter, `rm --force ...` or `network rm ...`.

    An interrupt that cut a creation short kills the client but not the daemon, which may still
    be finishing the object, so after one the removal is repeated until it removes something or
    SETTLE_SECONDS pass."""
    deadline = time.monotonic() + SETTLE_SECONDS
    while not docker(*command, check=False).strip() and interrupted:
        if time.monotonic() >= deadline:
            return
        time.sleep(SETTLE_STEP)


def _probed(args: tuple[str, ...]) -> Daemon | None:
    return None if args[0] == "info" else probe_daemon()


def available() -> bool:
    try:
        docker("info", "--format", "{{.ServerVersion}}", timeout=AVAILABLE_SECONDS)
    except SandboxError:
        return False
    return True


def _kept(path: Path) -> bool:
    """A file the build copies in, which is neither bytecode nor a cache of it."""
    return path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"


def _build_inputs(dockerfile: Path) -> list[Path]:
    """The files a build copies in from its directory, in a fixed order."""
    found: set[Path] = set()
    for match in COPY.finditer(dockerfile.read_text(encoding="utf-8")):
        words = shlex.split(match.group(1))
        if any(word.startswith("--from") for word in words):
            continue
        for word in (w for w in words[:-1] if not w.startswith("--")):
            source = dockerfile.parent / word
            found |= {p for p in source.rglob("*") if _kept(p)} if source.is_dir() else {source}
    return sorted(found)


def image_tag(dockerfile: Path = DOCKERFILE, name: str = IMAGE_NAME) -> str:
    """The tag for an image: a hash of its Dockerfile and the files the build copies in."""
    digest = hashlib.sha256(dockerfile.read_bytes())
    for path in _build_inputs(dockerfile):
        digest.update(path.relative_to(dockerfile.parent).as_posix().encode())
        digest.update(path.read_bytes())
    return f"{name}:{digest.hexdigest()[:16]}"


def image_exists(tag: str) -> bool:
    return bool(docker("image", "inspect", "--format", "{{.Id}}", tag, check=False).strip())


def build_image(
    dockerfile: Path = DOCKERFILE,
    name: str = IMAGE_NAME,
    timeout_seconds: float = BUILD_TIMEOUT_SECONDS,
) -> str:
    """Build the sandbox image unless its tag, derived from the directory's content, exists."""
    tag = image_tag(dockerfile, name)
    if image_exists(tag):
        return tag
    docker(
        "build",
        "--quiet",
        "--tag",
        tag,
        "--file",
        str(dockerfile),
        str(dockerfile.parent),
        timeout=timeout_seconds,
    )
    return tag

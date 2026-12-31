"""The docker command line as the trusted side uses it, and the image the sandboxes run."""

import hashlib
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping
from enum import Enum
from importlib import resources
from pathlib import Path


def images_dir() -> Path:
    """The Dockerfiles: inside the package in a wheel, at the repository root in a checkout."""
    packed = resources.files("relay_controller") / "_images"
    if isinstance(packed, Path) and packed.is_dir():
        return packed
    return Path(__file__).resolve().parents[4] / "images"


IMAGES = images_dir()
# Docker reads this one from the environment; unset or empty, the Dockerfiles default it.
BASE_REGISTRY = "RELAY_BASE_REGISTRY"
DOCKERFILE = IMAGES / "python" / "Dockerfile"
IMAGE_NAME = "relay-python"
COPY = re.compile(r"^\s*COPY\s+(.+)$", re.MULTILINE)
BUILD_TIMEOUT_SECONDS = 1800
PROBE_SECONDS = 10
AVAILABLE_SECONDS = 30
INTERRUPTED = 130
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
    the failure found, and None when none was made. `cut` says the client was ended before it
    finished, by a signal, by an interrupt that returns 130, or by its time limit, so what it
    asked for may still be done by the daemon."""

    def __init__(
        self, message: str = "", *, daemon: Daemon | None = None, cut: bool = False
    ) -> None:
        super().__init__(message)
        self.daemon = daemon
        self.cut = cut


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
        cut = isinstance(error, subprocess.TimeoutExpired)
        raise SandboxError(
            f"docker {args[0]} failed: {error}", daemon=_probed(args), cut=cut
        ) from error
    if check and done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        raise SandboxError(
            f"docker {args[0]} failed: {lines[-1] if lines else done.returncode}",
            daemon=_probed(args),
            cut=done.returncode < 0 or done.returncode == INTERRUPTED,
        )
    return done.stdout


def was_cut(error: BaseException) -> bool:
    """Whether `error` ended a docker call before the daemon was done with it: an interrupt, or a
    client that was signalled, interrupted or out of time."""
    return not isinstance(error, Exception) or (isinstance(error, SandboxError) and error.cut)


def remove(
    *command: str,
    after: BaseException | None = None,
    creating: bool = False,
    run: Callable[..., str] | None = None,
) -> None:
    """Run a removal, `rm --force ...` or `network rm ...`.

    `after` is the exception that leaves the block this runs in, None on a normal exit. An error
    in the removal never replaces it, and neither does a later interrupt replace an interrupt;
    an interrupt does replace an ordinary exception, so that a request to stop is not lost.

    `creating` says a create of the object was asked for and has not returned. A client that was
    cut short leaves the daemon to finish it, so the removal is repeated until it removes
    something or SETTLE_SECONDS pass. `run` is the caller's own `docker`, so that a caller whose
    docker is replaced has its removals replaced too."""
    ask = run or docker
    retry = creating and after is not None and was_cut(after)
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        try:
            if ask(*command, check=False).strip() or not retry:
                return
            if time.monotonic() >= deadline:
                return
            time.sleep(SETTLE_STEP)
        except BaseException as error:
            if after is None or (isinstance(after, Exception) and not isinstance(error, Exception)):
                raise
            return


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


def image_tag(
    dockerfile: Path = DOCKERFILE,
    name: str = IMAGE_NAME,
    build_args: Mapping[str, str] | None = None,
) -> str:
    """The tag for an image: a hash of its Dockerfile, its build arguments and the files the
    build copies in."""
    digest = hashlib.sha256(dockerfile.read_bytes())
    for key, value in sorted((build_args or {}).items()):
        digest.update(f"\0arg {key}={value}\0".encode())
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
    build_args: Mapping[str, str] | None = None,
) -> str:
    """Build the sandbox image unless its tag, derived from the directory's content and the
    build arguments, exists."""
    tag = image_tag(dockerfile, name, build_args)
    if image_exists(tag):
        return tag
    docker(
        "build",
        "--quiet",
        *(f"--build-arg={key}={value}" for key, value in sorted((build_args or {}).items())),
        *(
            [f"--build-arg={BASE_REGISTRY}"]
            if os.environ.get(BASE_REGISTRY) and f"ARG {BASE_REGISTRY}" in dockerfile.read_text()
            else []
        ),
        "--tag",
        tag,
        "--file",
        str(dockerfile),
        str(dockerfile.parent),
        timeout=timeout_seconds,
    )
    return tag

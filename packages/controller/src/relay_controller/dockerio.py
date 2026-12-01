"""The docker command line as the trusted side uses it, and the image the sandboxes run."""

import hashlib
import re
import shlex
import subprocess
from pathlib import Path

IMAGES = Path(__file__).resolve().parents[4] / "images"
DOCKERFILE = IMAGES / "python" / "Dockerfile"
IMAGE_NAME = "relay-python"
COPY = re.compile(r"^\s*COPY\s+(.+)$", re.MULTILINE)
BUILD_TIMEOUT_SECONDS = 1800


class SandboxError(Exception):
    """Docker itself failed: the candidate is not at fault."""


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
        raise SandboxError(f"docker {args[0]} failed: {error}") from error
    if check and done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        raise SandboxError(f"docker {args[0]} failed: {lines[-1] if lines else done.returncode}")
    return done.stdout


def available() -> bool:
    try:
        docker("info", "--format", "{{.ServerVersion}}", timeout=30)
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

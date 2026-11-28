"""The docker command line as the trusted side uses it, and the image the sandboxes run."""

import hashlib
import subprocess
from pathlib import Path

UNMOUNTABLE = frozenset(',"\n\r')
IMAGES = Path(__file__).resolve().parents[4] / "images"
DOCKERFILE = IMAGES / "python" / "Dockerfile"
IMAGE_NAME = "relay-python"
BUILD_TIMEOUT_SECONDS = 3 * 3600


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


def image_tag(dockerfile: Path = DOCKERFILE, name: str = IMAGE_NAME) -> str:
    """The tag for an image, derived from its Dockerfile and any other file in its directory."""
    digest = hashlib.sha256(dockerfile.read_bytes())
    for path in sorted(dockerfile.parent.rglob("*")):
        if path.is_file() and path != dockerfile:
            digest.update(path.relative_to(dockerfile.parent).as_posix().encode())
            digest.update(path.read_bytes())
    return f"{name}:{digest.hexdigest()[:16]}"


def build_image(dockerfile: Path = DOCKERFILE, name: str = IMAGE_NAME) -> str:
    """Build the sandbox image unless its tag, derived from the directory's content, exists."""
    tag = image_tag(dockerfile, name)
    if docker("image", "inspect", "--format", "{{.Id}}", tag, check=False).strip():
        return tag
    docker(
        "build",
        "--quiet",
        "--tag",
        tag,
        "--file",
        str(dockerfile),
        str(dockerfile.parent),
        timeout=BUILD_TIMEOUT_SECONDS,
    )
    return tag

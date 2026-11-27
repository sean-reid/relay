"""The docker command line as the trusted side uses it, and the image the sandboxes run."""

import hashlib
import subprocess
from pathlib import Path

UNMOUNTABLE = frozenset(',"\n\r')
DOCKERFILE = Path(__file__).resolve().parents[4] / "images" / "python" / "Dockerfile"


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


def image_tag(dockerfile: Path = DOCKERFILE) -> str:
    digest = hashlib.sha256(dockerfile.read_bytes()).hexdigest()[:16]
    return f"relay-python:{digest}"


def build_image(dockerfile: Path = DOCKERFILE) -> str:
    """Build the sandbox image unless its tag, derived from the Dockerfile's content, exists."""
    tag = image_tag(dockerfile)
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
        timeout=1800,
    )
    return tag

"""~/.relay/env, which the CLI reads. A different file that is already there is never replaced."""

import os
from pathlib import Path

from relay_cli import config
from relay_cloud.errors import CloudError

WRITTEN, CURRENT, BESIDE = "written", "current", "beside"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    temporary = path.with_name(f".{path.name}.partial")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    os.replace(temporary, path)


def _same(path: Path, wanted: dict[str, str]) -> bool | None:
    """True or False for a readable file, None for one that is not a valid env file."""
    try:
        return config.read(path) == wanted
    except config.EnvFileError:
        return None


def save(text: str, base: Path, prefix: str) -> tuple[Path, str]:
    path = base / "env"
    try:
        wanted = config.parse(text, path)
    except config.EnvFileError:
        raise CloudError(
            "The settings the deployment printed are not in a form I can save."
        ) from None
    if not path.exists():
        _write(path, text)
        return path, WRITTEN
    if _same(path, wanted):
        return path, CURRENT
    beside = base / f"env.{prefix}"
    if not (beside.exists() and _same(beside, wanted)):
        _write(beside, text)
    return beside, BESIDE

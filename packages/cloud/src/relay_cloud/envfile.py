"""~/.relay/env, which the CLI reads. A file that is already there is never replaced."""

import os
from pathlib import Path

from relay_cli import config
from relay_cloud.errors import CloudError

WRITTEN, CURRENT, BESIDE = "written", "current", "beside"
SIDE_FILES = 9


def _create(path: Path, text: str) -> bool:
    """Writes the file only if nothing is there; True when it did."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.partial")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    try:
        os.link(temporary, path)
    except FileExistsError:
        return False
    finally:
        temporary.unlink()
    return True


def _same(path: Path, wanted: dict[str, str]) -> bool | None:
    """True or False for a readable file, None for one that is not a valid env file."""
    try:
        return config.read(path) == wanted
    except config.EnvFileError:
        return None


def _current(path: Path, wanted: dict[str, str]) -> bool:
    """Whether agentctl reads the wanted settings from the file, whatever else it holds."""
    try:
        found = config.read(path)
    except config.EnvFileError:
        return False
    return {key: value for key, value in found.items() if key in config.ENV_KEYS} == wanted


def _wanted(text: str, path: Path) -> dict[str, str]:
    try:
        return config.parse(text, path)
    except config.EnvFileError:
        raise CloudError(
            "The settings the deployment printed are not in a form I can save."
        ) from None


def _candidates(base: Path, tag: str) -> list[Path]:
    side = base / f"env.{tag}"
    return [side, *(base / f"env.{tag}.{n}" for n in range(1, SIDE_FILES + 1))]


def outcome(text: str, base: Path, tag: str) -> tuple[Path, str]:
    """Where the settings would go and what it would take, without writing anything."""
    path = base / "env"
    wanted = _wanted(text, path)
    if not path.exists():
        return path, WRITTEN
    if _current(path, wanted):
        return path, CURRENT
    for side in _candidates(base, tag):
        if not side.exists() or _same(side, wanted):
            return side, BESIDE
    raise CloudError(f"There are already {SIDE_FILES + 1} files like {base}/env.{tag}. Clear some.")


def save(text: str, base: Path, tag: str) -> tuple[Path, str]:
    """Writes the settings to ~/.relay/env, or beside it when a different file is there."""
    for _ in range(SIDE_FILES + 2):
        path, how = outcome(text, base, tag)
        if how == CURRENT or (how == BESIDE and path.exists()):
            return path, how
        if _create(path, text):
            return path, how
    raise CloudError("The env files kept changing while I wrote them. Run me again.")


def for_api(base: Path, tag: str, api_url: str) -> str | None:
    """The text of the saved settings file that points at this API, None when there is none."""
    for path in (*_candidates(base, tag), base / "env"):
        try:
            found = config.read(path)
            if found.get("RELAY_API_URL", "").rstrip("/") == api_url.rstrip("/"):
                return path.read_text()
        except (config.EnvFileError, OSError):
            continue
    return None


def _split(text: str, base: Path, tag: str) -> tuple[list[Path], list[Path]]:
    """The files of this deployment that hold exactly the settings it printed, and the ones that
    differ."""
    present = [p for p in (base / "env", *_candidates(base, tag)) if p.exists()]
    if not text:
        return [], present
    wanted = _wanted(text, base / "env")
    same = [p for p in present if _same(p, wanted)]
    return same, [p for p in present if p not in same]


def differing(text: str, base: Path, tag: str) -> list[Path]:
    """The files that are there and would be left alone, which changes nothing."""
    return _split(text, base, tag)[1]


def remove(text: str, base: Path, tag: str) -> tuple[list[Path], list[Path]]:
    """Deletes ~/.relay/env and the side files of this deployment when they hold exactly the
    settings it printed; returns what was deleted and what was left because it differs."""
    gone, left = _split(text, base, tag)
    for path in gone:
        path.unlink(missing_ok=True)
    return gone, left

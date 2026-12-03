"""What the host's update units reported for this boot, read from the files they leave."""

from collections.abc import Callable, Mapping
from pathlib import Path

from relay_domain.lifecycle import HostUpdate

RUN_DIRECTORY_VARIABLE = "RELAY_RUN_DIR"
RUN_DIRECTORY = "/run/relay"
FAILED = "failed"

__all__ = ["RUN_DIRECTORY_VARIABLE", "host_update_of"]


def _failed(directory: Path, kind: str) -> bool:
    """Whether `update-<kind>.result` says the unit failed; a missing or unreadable file does not."""
    try:
        return (directory / f"update-{kind}.result").read_text("utf-8").strip() == FAILED
    except (OSError, ValueError):
        return False


def host_update_of(environ: Mapping[str, str], warn: Callable[[str], None]) -> HostUpdate:
    """`code_failed` when the code update failed, else `os_failed` when the package update did,
    else `ok`. Both failing is `code_failed`; each failure is told to `warn`."""
    directory = Path(environ.get(RUN_DIRECTORY_VARIABLE, RUN_DIRECTORY))
    os_failed = _failed(directory, "os")
    code_failed = _failed(directory, "code")
    if os_failed:
        warn("loop: the host's package update failed this boot")
    if code_failed:
        warn("loop: the host's code update failed this boot")
    if code_failed:
        return HostUpdate.CODE_FAILED
    return HostUpdate.OS_FAILED if os_failed else HostUpdate.OK

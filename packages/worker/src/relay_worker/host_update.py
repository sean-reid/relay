"""What the host's update units reported for this boot, read from the files they leave.

The record's `HostUpdate` has no value for "not known", so a file that is missing, unreadable or
not `ok` or `failed` is told to `warn` and the record says `ok`: nothing else can be said. The
record is `ok` only when every file read `ok` and is a failure only when a file read `failed`.
No reader of `host_update` exists yet in the lifecycle function.
"""

from collections.abc import Callable, Mapping
from pathlib import Path

from relay_domain.lifecycle import HostUpdate

RUN_DIRECTORY_VARIABLE = "RELAY_RUN_DIR"
RUN_DIRECTORY = "/run/relay"
FAILED = "failed"
OK = "ok"

__all__ = ["RUN_DIRECTORY_VARIABLE", "host_update_of"]


def _result(path: Path) -> str:
    """`ok` or `failed` as the unit wrote it, else why the file says nothing."""
    try:
        text = path.read_text("utf-8").strip()
    except FileNotFoundError:
        return "missing"
    except PermissionError:
        return "permission denied"
    except (OSError, ValueError):
        return "unreadable"
    return text if text in (OK, FAILED) else "not ok or failed"


def host_update_of(environ: Mapping[str, str], warn: Callable[[str], None]) -> HostUpdate:
    """`code_failed` when the code update failed, else `os_failed` when the package update did,
    else `ok`. Both failing is `code_failed`; each failure and each file that says nothing is
    told to `warn` once."""
    directory = Path(environ.get(RUN_DIRECTORY_VARIABLE, RUN_DIRECTORY))
    found: dict[str, str] = {}
    for kind in ("os", "code"):
        path = directory / f"update-{kind}.result"
        found[kind] = _result(path)
        if found[kind] == FAILED:
            warn(f"loop: the host's {kind} update failed this boot")
        elif found[kind] != OK:
            warn(f"loop: {path} is {found[kind]}, so whether the {kind} update failed is not known")
    if found["code"] == FAILED:
        return HostUpdate.CODE_FAILED
    return HostUpdate.OS_FAILED if found["os"] == FAILED else HostUpdate.OK

"""The configuration pytest read, which a plugin prints at any verbosity.

A pytest check runs with a small plugin loaded through the environment of its own run. The plugin
is written under /tmp in a container, from a variable of the run, and read from the controller's
own package locally; it prints
the rootdir and inifile, relative to the tree, behind a nonce the controller chose. The check
fails when that file is one the attempt wrote, or when no line was printed.
"""

import base64
import json
import posixpath
import secrets
from collections.abc import Sequence
from pathlib import Path

from relay_controller.pytest_sessions import loads, single

MODULE = "relay_pytest_report"
MARKER = "relay-pytest-config"
PLUGIN_DIR = Path(__file__).parent / "pytest_report"
DIRECTORY = "/tmp/relay-pytest"
PASSED_AS = "RELAY_PYTEST_SOURCE"
TREE = "/work"
LINE_BYTES = 1 << 20
ROOT_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)
PRELUDE_STATUS = 119
WRITE = (
    f'd={DIRECTORY}; mkdir -p "$d" && python3 -c \'import base64, os, sys; '
    f'open(sys.argv[1], "wb").write(base64.b64decode(os.environ["{PASSED_AS}"], validate=True))\' '
    f'"$d/{MODULE}.py" || {{ echo "relay: the pytest plugin could not be written" >&2; '
    f'exit {PRELUDE_STATUS}; }}; "$@"; c=$?; '
    f'[ "$c" -eq {PRELUDE_STATUS} ] && c=1; exit "$c"'
)


class Reading:
    """A check run with the plugin loaded: the nonce it prints behind, and, once the runner has
    taken the variables, whether that run was in a container."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.isolated: bool | None = None

    def variables(self, tree: Path, isolated: bool) -> dict[str, str]:
        self.isolated = isolated
        found = {
            "PYTHONPATH": DIRECTORY if isolated else str(PLUGIN_DIR),
            "PYTEST_ADDOPTS": f"-p {MODULE}",
            "RELAY_PYTEST_NONCE": self.token,
            "RELAY_PYTEST_TREE": TREE if isolated else str(tree),
        }
        if isolated:
            found[PASSED_AS] = base64.b64encode((PLUGIN_DIR / f"{MODULE}.py").read_bytes()).decode()
        return found

    @staticmethod
    def wrap(argv: Sequence[str]) -> tuple[str, ...]:
        """`argv` run after the plugin is written to a directory outside the tree."""
        return ("sh", "-c", WRITE, "sh", *argv)

    @property
    def plugin(self) -> str:
        return DIRECTORY if self.isolated else str(PLUGIN_DIR.resolve())


def reading(argv: tuple[str, ...]) -> Reading | None:
    """The reading for a check whose argv starts a pytest session the plugin loads into."""
    return Reading(secrets.token_hex(16)) if loads(argv) else None


def relaxable(argv: tuple[str, ...]) -> bool:
    """Whether the argv starts exactly one pytest session as one command, so a config file the
    task wrote is caught when the check runs and init need not cover config at any depth."""
    return single(argv)


def reports(log: Path, token: str) -> list[dict[str, object]] | None:
    """Every report line behind `token` in the stored log, read from its first byte to its last;
    None when the log cannot be read."""
    prefix = f"{MARKER} {token} ".encode()
    found: list[dict[str, object]] = []
    try:
        with log.open("rb") as source:
            continued = False
            while chunk := source.readline(LINE_BYTES):
                whole = chunk.endswith(b"\n")
                if not continued and chunk.startswith(prefix) and whole:
                    try:
                        report = json.loads(chunk[len(prefix) :])
                    except ValueError:
                        report = None
                    if isinstance(report, dict):
                        found.append(report)
                continued = not whole
    except OSError:
        return None
    return found


def _shadowing(touched: tuple[str, ...]) -> str | None:
    for path in touched:
        for part in path.split("/"):
            if part == MODULE or part.startswith(f"{MODULE}."):
                return path
    return None


def judge(
    found: list[dict[str, object]], read: Reading, touched: tuple[str, ...] | None
) -> tuple[str, bool] | None:
    """Why the run's configuration report fails the check, or the path of the file the attempt
    wrote that pytest read, flagged True; None when it is sound or cannot be judged."""
    if touched is not None and (shadow := _shadowing(touched)) is not None:
        return f"the attempt wrote {shadow}, which would replace the report plugin", False
    if read.isolated is None:
        return (
            "relay did not load its pytest plugin into this run, so the configuration pytest read is unknown",
            False,
        )
    if not found:
        return "pytest passed without printing the configuration it read", False
    for report in found:
        if report.get("plugin") != read.plugin:
            return "the report plugin that ran is not the one relay mounted", False
    if touched is None:
        return None
    written = set(touched)
    for report in found:
        ini = report.get("inifile")
        root = report.get("rootdir")
        if isinstance(ini, str):
            candidates = [ini]
        elif ini is None and isinstance(root, str):
            candidates = [posixpath.normpath(posixpath.join(root, name)) for name in ROOT_FILES]
        else:
            candidates = []
        for path in candidates:
            if path in written:
                return path, True
    return None

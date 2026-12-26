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
import re
import secrets
from collections.abc import Sequence
from pathlib import Path

from relay_controller import evidence_pytest
from relay_controller.runners import is_pytest, shell_script

MODULE = "relay_pytest_report"
MARKER = "relay-pytest-config"
PLUGIN_DIR = Path(__file__).parent / "pytest_report"
DIRECTORY = "/tmp/relay-pytest"
PASSED_AS = "RELAY_PYTEST_SOURCE"
TREE = "/work"
HEAD_BYTES = 65536
OVERRIDDEN = ("PYTHONPATH", "PYTEST_ADDOPTS")
ROOT_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)
INFORMATION = ("-h", "-V")
WRITE = (
    f'd={DIRECTORY}; mkdir -p "$d" && printf %s "${PASSED_AS}" | base64 -d > "$d/{MODULE}.py" '
    '|| exit 1; exec "$@"'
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


def _information(args: Sequence[str]) -> bool:
    for word in args:
        if word == "--":
            return False
        if word in INFORMATION or word.partition("=")[0] in evidence_pytest.NO_SESSION:
            return True
    return False


def loads_plugin(argv: tuple[str, ...]) -> bool:
    """Whether a check with this argv starts a pytest session the plugin loads into."""
    if not is_pytest(argv):
        return False
    args = evidence_pytest.arguments(argv)
    return args is None or not _information(args)


def reading(argv: tuple[str, ...]) -> Reading | None:
    return Reading(secrets.token_hex(16)) if loads_plugin(argv) else None


def overrides(argv: tuple[str, ...]) -> list[str]:
    """The variables the plugin needs that this argv sets itself, which replaces them."""
    words = [*argv, *(shell_script(argv) or ())]
    return [
        name
        for name in OVERRIDDEN
        if any(re.match(rf"(?:export\s+)?{name}=", word) for word in words)
    ]


def _lines(text: str, token: str) -> list[dict[str, object]]:
    found = []
    for match in re.finditer(rf"^{MARKER} {re.escape(token)} (\{{.*\}})$", text, re.MULTILINE):
        try:
            report = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(report, dict):
            found.append(report)
    return found


def _shadowing(touched: tuple[str, ...]) -> str | None:
    for path in touched:
        for part in path.split("/"):
            if part == MODULE or part.startswith(f"{MODULE}."):
                return path
    return None


def head(log: Path) -> str | None:
    """The first bytes of the log, where the plugin prints before any test output."""
    try:
        with log.open("rb") as source:
            return source.read(HEAD_BYTES).decode(errors="replace")
    except OSError:
        return None


def judge(text: str, read: Reading, touched: tuple[str, ...] | None) -> tuple[str, bool] | None:
    """Why the run's configuration report fails the check, or the path of the file the attempt
    wrote that pytest read, flagged True; None when it is sound or cannot be judged."""
    if touched is not None and (shadow := _shadowing(touched)) is not None:
        return f"the attempt wrote {shadow}, which would replace the report plugin", False
    reports = _lines(text, read.token)
    if not reports:
        return "pytest passed without printing the configuration it read", False
    for report in reports:
        if report.get("plugin") != read.plugin:
            return "the report plugin that ran is not the one relay mounted", False
    if touched is None:
        return None
    written = set(touched)
    for report in reports:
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

"""The configuration pytest read, which a plugin prints from `pytest_configure` at any verbosity.

A check that passed on a pytest run with a report of its own is judged here: pytest read a
configuration file the attempt wrote, or its plugin printed nothing. The plugin is mounted
read-only in a container and read from the controller's own package locally; it prints behind a
nonce the controller chose, with the paths relative to the tree.
"""

import json
import posixpath
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from relay_controller import evidence_pytest
from relay_controller.runners import is_pytest

MODULE = "relay_pytest_report"
MARKER = "relay-pytest-config"
PLUGIN_DIR = Path(__file__).parent / "pytest_report"
MOUNT = "/opt/relay-pytest"
TREE = "/work"
ROOT_FILES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)


@dataclass(frozen=True)
class Reading:
    """A check run with the plugin loaded: the nonce it prints behind, and where it ran."""

    token: str
    isolated: bool

    def variables(self, tree: Path) -> dict[str, str]:
        return {
            "PYTHONPATH": MOUNT if self.isolated else str(PLUGIN_DIR),
            "PYTEST_ADDOPTS": f"-p {MODULE}",
            "RELAY_PYTEST_NONCE": self.token,
            "RELAY_PYTEST_TREE": TREE if self.isolated else str(tree),
        }

    @property
    def plugin(self) -> str:
        return MOUNT if self.isolated else str(PLUGIN_DIR.resolve())


def reading(argv: tuple[str, ...], isolated: bool) -> Reading | None:
    """The reading for a check whose argv starts pytest, unless it only prints information."""
    if not is_pytest(argv):
        return None
    args = evidence_pytest.arguments(argv)
    if args is not None and not evidence_pytest.known(args):
        return None
    return Reading(secrets.token_hex(16), isolated)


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
            if part == MODULE or part == f"{MODULE}.py":
                return path
    return None


def judge(text: str, read: Reading, touched: tuple[str, ...] | None) -> tuple[str, bool] | None:
    """Why the run's configuration report fails the check, or the path of the file the attempt
    wrote that pytest read, flagged True; None when it is sound or cannot be judged."""
    if touched is not None and (shadow := _shadowing(touched)) is not None:
        return f"the attempt wrote {shadow}, which would replace the report plugin", False
    reports = _lines(text, read.token)
    if not reports:
        return "pytest passed without printing the configuration it read", False
    if touched is None:
        return None
    written = set(touched)
    for report in reports:
        if report.get("plugin") != read.plugin:
            return "the report plugin that ran is not the one relay mounted", False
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

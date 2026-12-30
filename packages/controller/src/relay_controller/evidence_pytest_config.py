"""The configuration pytest read, a second line behind the protected paths init lists.

A check that names pytest gets a small plugin on PYTHONPATH, loaded through its pytest11 entry
point, so a run that loses PYTHONPATH runs without it. The plugin prints the rootdir and inifile
behind a nonce the controller chose, and a report that names a file the attempt wrote fails the
check. Code in the test process can blank the lines, so a missing one decides nothing.
"""

import base64
import contextlib
import json
import os
import posixpath
import secrets
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

MODULE = "relay_pytest_report"
MARKER = "relay-pytest-config"
SOURCE = Path(__file__).parent / "pytest_report" / f"{MODULE}.py"
DIST = f"{MODULE}-0.dist-info"
METADATA = f"Metadata-Version: 2.1\nName: {MODULE}\nVersion: 0\n"
ENTRY_POINTS = f"[pytest11]\n{MODULE} = {MODULE}\n"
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


def _printed(text: str) -> str:
    return text.replace("\n", "\\n")


# `-I` keeps a module in the tree from being imported in place of the standard library's.
WRITE = (
    f'd={DIRECTORY}; mkdir -p "$d/{DIST}" && python3 -I -c \'import base64, os, sys; '
    f'open(sys.argv[1], "wb").write(base64.b64decode(os.environ["{PASSED_AS}"]))\' '
    f'"$d/{MODULE}.py" && printf \'{_printed(METADATA)}\' > "$d/{DIST}/METADATA" && '
    f"printf '{_printed(ENTRY_POINTS)}' > \"$d/{DIST}/entry_points.txt\" && "
    'export PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}$d"; '
    f'unset {PASSED_AS}; exec "$@"'
)


class Reading:
    """A check run with the plugin: the nonce it prints behind and, once the runner has taken the
    variables, the paths the tree had in that run."""

    def __init__(self, token: str) -> None:
        self.token = token
        self.trees: tuple[str, ...] = ()
        self._directory = ""

    @contextlib.contextmanager
    def written_out(self) -> Iterator[None]:
        """Keep the plugin on disk, outside the tree, for a run on this machine."""
        with tempfile.TemporaryDirectory(prefix="relay-pytest-") as directory:
            dist = Path(directory, DIST)
            dist.mkdir()
            (dist / "METADATA").write_text(METADATA)
            (dist / "entry_points.txt").write_text(ENTRY_POINTS)
            Path(directory, f"{MODULE}.py").write_bytes(SOURCE.read_bytes())
            self._directory = directory
            yield

    def variables(self, tree: Path, isolated: bool) -> dict[str, str]:
        found = {"RELAY_PYTEST_NONCE": self.token}
        if isolated:
            self.trees = (TREE,)
            found[PASSED_AS] = base64.b64encode(SOURCE.read_bytes()).decode()
        else:
            self.trees = (str(tree), os.path.realpath(tree))
            found["PYTHONPATH"] = self._directory
        return found

    @staticmethod
    def wrap(argv: Sequence[str]) -> tuple[str, ...]:
        """`argv` run after the plugin is written to a directory outside the tree. It runs
        all the same when the plugin cannot be written."""
        return ("sh", "-c", WRITE, "sh", *argv)


def reading(argv: tuple[str, ...]) -> Reading | None:
    """The reading for a check whose argv names pytest."""
    return Reading(secrets.token_hex(16)) if any("pytest" in word for word in argv) else None


def reports(log: Path, token: str) -> list[dict[str, object]]:
    """Every report line behind `token` in the stored log, read from its first byte to its last."""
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
                    except (ValueError, RecursionError):
                        report = None
                    if isinstance(report, dict):
                        found.append(report)
                continued = not whole
    except OSError:
        return []
    return found


def _named(report: dict[str, object]) -> list[str]:
    """The absolute paths of the files a report says pytest read."""
    root, ini = report.get("rootdir"), report.get("inifile")
    if isinstance(ini, str):
        found = [ini, report.get("target")]
    elif ini is None and isinstance(root, str):
        found = [posixpath.join(root, name) for name in ROOT_FILES]
    else:
        found = []
    return [path for path in found if isinstance(path, str) and posixpath.isabs(path)]


def written(log: Path, read: Reading, touched: tuple[str, ...] | None) -> str | None:
    """The file the attempt wrote that pytest says it read, relative to the tree."""
    if not touched:
        return None
    for report in reports(log, read.token):
        for path in _named(report):
            for tree in read.trees:
                relative = posixpath.relpath(posixpath.normpath(path), tree)
                if relative in touched:
                    return relative
    return None

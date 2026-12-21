"""Trees, a snapshot check, and a run of it by the local runner, for the snapshot tests."""

import sys
from pathlib import Path

from check_support import definition

from relay_controller.checks import run_check
from relay_domain.acceptance import CheckDefinition
from relay_domain.tasks import CheckRecord

COMMIT = "c" * 40
REPORT = (
    "import pathlib, sys\n"
    "rows = pathlib.Path('rows.txt').read_text().splitlines()\n"
    "for row in rows:\n"
    "    sys.stdout.write(row.upper() + '\\n')\n"
    "out = pathlib.Path('out')\n"
    "out.mkdir(exist_ok=True)\n"
    "(out / 'report.txt').write_text('\\n'.join(rows) + '\\n')\n"
)
ROWS = "alpha 1\nbeta 2\ngamma 3\n"
CHANGE_BETA = "--- stdout\n+++ stdout\n@@ -1,3 +1,3 @@\n ALPHA 1\n-BETA 2\n+BETA 20\n GAMMA 3\n"


def tree(root: Path, name: str, rows: str, diff: str = CHANGE_BETA) -> Path:
    path = root / name
    path.mkdir()
    (path / "report.py").write_text(REPORT)
    (path / "rows.txt").write_text(rows)
    (path / "table.diff").write_text(diff)
    return path


def snapshot(**fields: object) -> CheckDefinition:
    return definition(
        sys.executable, "report.py", adapter="snapshot", expected_diff="table.diff", **fields
    )


def run(
    root: Path,
    candidate: str,
    check: CheckDefinition | None = None,
    base_rows: str = ROWS,
    diff: str = CHANGE_BETA,
) -> CheckRecord:
    base = tree(root, "base", base_rows, diff)
    work = tree(root, "candidate", candidate, diff)
    (root / "run").mkdir()
    return run_check(check or snapshot(), work, COMMIT, root / "run", "evidence", base_tree=base)

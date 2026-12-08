import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_cloud_tests_leave_no_aws_variable_for_the_tests_that_run_after_them(
    tmp_path: Path,
) -> None:
    after = tmp_path / "test_after.py"
    after.write_text(
        "import os\n\n\n"
        "def test_nothing_of_the_cloud_sandbox_is_left():\n"
        "    left = [n for n in os.environ if n.startswith(('AWS_', 'RELAY_AWS', 'RELAY_TEST'))]\n"
        "    assert left == []\n"
    )
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "packages/cloud/tests/test_stand_in_state.py",
            "packages/cloud/tests/test_terminal.py",
            str(after),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        env={k: v for k, v in os.environ.items() if not k.startswith("AWS_")},
    )
    assert done.returncode == 0, done.stdout[-3000:]
    assert "passed" in done.stdout

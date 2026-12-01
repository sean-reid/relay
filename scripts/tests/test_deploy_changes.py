import subprocess
import sys
from pathlib import Path

import deploy_changes
import pytest

SCRIPT = Path(deploy_changes.__file__)
NONE = {"dashboard": False, "api": False}


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["README.md", "docs/x.md", ".github/workflows/ci.yml"], NONE),
        (["dashboard/src/main.ts"], NONE | {"dashboard": True}),
        (["scripts/deploy_dashboard.py"], NONE | {"dashboard": True}),
        (["packages/api/src/relay_api/app.py"], NONE | {"api": True}),
        (["packages/store/src/relay_store/s3.py"], NONE | {"api": True}),
        (["packages/domain/src/relay_domain/run.py"], NONE | {"api": True}),
        (["uv.lock"], NONE | {"api": True}),
        (["scripts/package-api.sh"], NONE | {"api": True}),
        (["scripts/deploy_api.py"], NONE | {"api": True}),
        (["packages/worker/src/relay_worker/loop.py"], NONE),
        (["packages/cli/src/relay_cli/main.py", "images/x"], NONE),
        (["infra/platform/api.tf"], NONE),
        (["dashboard/a.ts", "packages/api/b.py"], {"dashboard": True, "api": True}),
    ],
)
def test_needed(paths: list[str], expected: dict[str, bool]) -> None:
    assert deploy_changes.needed(paths) == expected


def run(stdin: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def test_prints_both_lines() -> None:
    result = run("dashboard/a.ts\n")
    assert result.stdout.splitlines() == ["dashboard=true", "api=false"]


def test_all_turns_both_on_for_no_paths() -> None:
    assert run("", "--all").stdout.splitlines() == ["dashboard=true", "api=true"]


def test_an_unknown_argument_exits_2() -> None:
    assert run("", "--nope").returncode == 2

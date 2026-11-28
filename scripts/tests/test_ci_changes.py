import subprocess
import sys
from pathlib import Path

import pytest

import ci_changes

ROOT = Path(__file__).resolve().parents[2]
ALL = {"python": True, "dashboard": True, "infra": True}
NONE = {"python": False, "dashboard": False, "infra": False}


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["packages/store/src/relay_store/s3.py"], NONE | {"python": True}),
        (["uv.lock"], NONE | {"python": True}),
        (["pyproject.toml", "schemas/run-summary.schema.json"], NONE | {"python": True}),
        (["scripts/package-api.sh"], NONE | {"python": True}),
        (["images/python/Dockerfile", ".python-version"], NONE | {"python": True}),
        (["dashboard/src/views/runs.ts"], NONE | {"dashboard": True}),
        (["dashboard/tests/real/seed.py"], NONE | {"python": True, "dashboard": True}),
        (["infra/platform/api.tf"], NONE | {"infra": True}),
        (
            ["infra/platform/api.tf", "packages/api/src/relay_api/config.py"],
            ALL | {"dashboard": False},
        ),
        (["README.md", "CHANGELOG.md", "version.txt", ".release-please-manifest.json"], NONE),
        ([], NONE),
    ],
)
def test_a_change_turns_on_the_groups_its_paths_belong_to(
    paths: list[str], expected: dict[str, bool]
) -> None:
    assert ci_changes.needed(paths) == expected


@pytest.mark.parametrize(
    "path",
    [".github/workflows/ci.yml", "Makefile", ".tool-versions", "docs/notes.md", "packages"],
)
def test_a_path_nobody_listed_turns_everything_on(path: str) -> None:
    assert ci_changes.needed(["README.md", path]) == ALL


def test_every_group_the_workflow_reads_is_printed() -> None:
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ci_changes.py")],
        input="infra/bootstrap/main.tf\n\nREADME.md\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.splitlines() == ["python=false", "dashboard=false", "infra=true"]
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8")
    for group in ci_changes.GROUPS:
        assert f"steps.paths.outputs.{group}" in workflow
        assert f"needs.changes.outputs.{group} == 'true'" in workflow


def test_every_tracked_file_belongs_to_a_group_or_needs_no_job() -> None:
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split("\n")
    unknown = sorted(
        path
        for path in tracked
        if path
        and path != ".github/workflows/ci.yml"
        and path not in ci_changes.NO_JOBS
        and not any(path.startswith(ci_changes.PREFIXES[group]) for group in ci_changes.GROUPS)
    )
    assert unknown == []

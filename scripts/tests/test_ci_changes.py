import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

import ci_changes

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
ALL = dict.fromkeys(("python", "dashboard", "infra", "cloud", "pages", "lean"), True)
NONE = dict.fromkeys(ALL, False)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["packages/store/src/relay_store/s3.py"], NONE | {"python": True}),
        (["uv.lock"], NONE | {"python": True, "cloud": True}),
        (
            ["pyproject.toml", "schemas/run-summary.schema.json"],
            NONE | {"python": True},
        ),
        (["scripts/package-api.sh"], NONE | {"python": True, "cloud": True}),
        (["scripts/package-broker.sh"], NONE | {"python": True, "cloud": True}),
        (["scripts/ci_cloud_tests.py"], NONE | {"python": True, "cloud": True}),
        (["packages/cloud/tests/conftest.py"], NONE | {"python": True, "cloud": True}),
        (["infra/worker/relay-disk"], NONE | {"infra": True}),
        (["images/python/Dockerfile"], NONE | {"python": True}),
        (["images/lean/Dockerfile"], NONE | {"python": True, "lean": True}),
        (["images/lean/relay-lean/driver.py"], NONE | {"python": True, "lean": True}),
        (
            ["packages/controller/src/relay_controller/lean_steps.py"],
            NONE | {"python": True, "lean": True},
        ),
        (
            ["packages/controller/src/relay_controller/container.py"],
            NONE | {"python": True, "lean": True},
        ),
        (["packages/controller/tests/test_lean_private.py"], NONE | {"python": True, "lean": True}),
        (
            ["packages/controller/tests/support/lean_image.py"],
            NONE | {"python": True, "lean": True},
        ),
        (
            ["packages/domain/src/relay_domain/lean_imports.py"],
            NONE | {"python": True, "lean": True},
        ),
        (["packages/worker/tests/test_script_lean.py"], NONE | {"python": True, "lean": True}),
        (
            ["packages/controller/src/relay_controller/sandbox_net.py"],
            NONE | {"python": True, "lean": True},
        ),
        (["packages/controller/src/relay_controller/loop.py"], NONE | {"python": True}),
        (["packages/worker/src/relay_worker/main.py"], NONE | {"python": True}),
        (["packages/domain/src/relay_domain/manifest.py"], NONE | {"python": True}),
        ([".python-version"], NONE | {"python": True, "cloud": True}),
        (["site/index.html", "README.md"], NONE | {"pages": True}),
        (["skills/handoff/SKILL.md"], NONE | {"pages": True}),
        (["site/index.html", "tests/pages/test_site.py"], NONE | {"pages": True}),
        (["dashboard/src/views/runs.ts"], NONE | {"dashboard": True}),
        (["dashboard/tests/real/seed.py"], NONE | {"python": True, "dashboard": True}),
        (["infra/platform/api.tf"], NONE | {"infra": True, "cloud": True}),
        (["infra/platform/worker_iam.tf"], NONE | {"python": True, "infra": True, "cloud": True}),
        (["infra/platform/worker.tf"], NONE | {"python": True, "infra": True, "cloud": True}),
        (
            ["infra/platform/api.tf", "packages/api/src/relay_api/config.py"],
            NONE | {"python": True, "infra": True, "cloud": True},
        ),
        (["README.md", "CHANGELOG.md", ".release-please-manifest.json"], NONE),
        (["CHANGELOG.md", "version.txt"], NONE | {"python": True}),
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


def test_the_script_prints_every_group() -> None:
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ci_changes.py")],
        input="infra/bootstrap/main.tf\n\nREADME.md\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.splitlines() == [
        "python=false",
        "dashboard=false",
        "infra=true",
        "cloud=true",
        "pages=false",
        "lean=false",
    ]


def test_each_job_runs_for_the_groups_it_depends_on() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text("utf-8"))
    jobs = workflow["jobs"]
    assert jobs["changes"]["outputs"] == {
        group: f"${{{{ steps.paths.outputs.{group} }}}}" for group in ci_changes.GROUPS
    }
    python = "needs.changes.outputs.python == 'true'"
    dashboard = "needs.changes.outputs.dashboard == 'true'"
    infra = "needs.changes.outputs.infra == 'true'"
    expected = {
        "check": python,
        "tests": python,
        "agent": python,
        "dynamodb": python,
        "stores": python,
        "api": python,
        "container": f"{python} || {dashboard}",
        "dashboard": f"{python} || {dashboard}",
        "infra": infra,
        "pages": "needs.changes.outputs.pages == 'true'",
        "infra-latest": infra,
        "cloud": "needs.changes.outputs.cloud == 'true'",
        "lean": "needs.changes.outputs.lean == 'true'",
    }
    gated = {name: job for name, job in jobs.items() if name != "changes"}
    assert {name: job.get("if") for name, job in gated.items()} == expected
    assert {job.get("needs") for job in gated.values()} == {"changes"}


def test_the_pages_job_lints_and_runs_the_tests_only_it_may_get() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["pages"]["steps"]
    commands = {step["run"] for step in steps if "run" in step}
    assert commands >= {
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy",
        "uv run pytest -q tests/pages",
    }


def test_the_pages_tests_also_run_and_are_typed_with_the_rest() -> None:
    tool = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["tool"]
    assert "tests" in tool["pytest"]["ini_options"]["testpaths"]
    assert "tests" in tool["mypy"]["files"]


def test_runs_on_main_share_no_group_and_only_pull_requests_cancel() -> None:
    concurrency = yaml.safe_load(WORKFLOW.read_text("utf-8"))["concurrency"]
    assert concurrency == {
        "group": "ci-${{ github.event_name == 'pull_request' && github.ref || github.sha }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_every_tracked_file_belongs_to_a_group_or_needs_no_job() -> None:
    tracked = subprocess.run(
        ["git", "-c", "core.quotePath=false", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")
    unknown = sorted(
        path
        for path in tracked
        if path
        and path not in {".github/workflows/ci.yml", ".github/workflows/deploy.yml"}
        and path not in ci_changes.NO_JOBS
        and not any(path.startswith(ci_changes.PREFIXES[group]) for group in ci_changes.GROUPS)
    )
    assert unknown == []


def test_ci_runs_on_pull_requests_main_weekly_and_by_hand() -> None:
    triggers = yaml.safe_load(WORKFLOW.read_text("utf-8"))[True]
    assert set(triggers) == {"push", "pull_request", "schedule", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]}
    assert triggers["pull_request"] == {"branches": ["main"]}
    assert [entry["cron"] for entry in triggers["schedule"]] == ["17 9 * * 1"]


def test_a_run_with_no_base_commit_turns_every_group_on() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["changes"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "paths")
    assert "echo .github/workflows/ci.yml | python3 scripts/ci_changes.py" in script
    assert ci_changes.needed([".github/workflows/ci.yml"]) == ALL


def test_a_push_diffs_against_the_commit_before_it() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["changes"]["steps"]
    env = next(step["env"] for step in steps if step.get("id") == "paths")
    assert env["BASE"] == "${{ github.event.pull_request.base.sha || github.event.before }}"

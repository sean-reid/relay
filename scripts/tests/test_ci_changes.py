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
            NONE | {"python": True, "cloud": True},
        ),
        (["packages/store/pyproject.toml"], NONE | {"python": True, "cloud": True}),
        (["scripts/package-api.sh"], NONE | {"python": True, "cloud": True}),
        (["scripts/package-broker.sh"], NONE | {"python": True, "cloud": True}),
        (["scripts/ci_cloud_tests.py"], NONE | {"python": True, "cloud": True}),
        (["packages/cloud/tests/conftest.py"], NONE | {"python": True, "cloud": True}),
        (["infra/worker/relay-disk"], NONE | {"infra": True}),
        (["images/python/Dockerfile"], NONE | {"python": True}),
        (["images/lean/Dockerfile"], NONE | {"python": True, "lean": True}),
        (["images/lean/relay-lean/driver.py"], NONE | {"python": True, "lean": True}),
        (["images/lean-core/build-args"], NONE | {"python": True, "lean": True}),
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
        (["infra/relay/api.tf"], NONE | {"infra": True, "cloud": True}),
        (["infra/relay/worker_iam.tf"], NONE | {"python": True, "infra": True, "cloud": True}),
        (["infra/relay/worker.tf"], NONE | {"python": True, "infra": True, "cloud": True}),
        (["infra/relay/first-boot.sh"], NONE | {"infra": True, "cloud": True}),
        (["infra/examples/existing-stack/main.tf"], NONE | {"infra": True, "cloud": True}),
        (["infra/platform/worker_iam.tf"], NONE | {"python": True, "infra": True, "cloud": True}),
        (["infra/platform/worker.tf"], NONE | {"python": True, "infra": True, "cloud": True}),
        (
            ["infra/platform/api.tf", "packages/api/src/relay_api/config.py"],
            NONE | {"python": True, "infra": True, "cloud": True},
        ),
        (
            ["infra/relay/api.tf", "packages/api/src/relay_api/config.py"],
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
        "heavy=false",
    ]


def test_each_job_runs_for_the_groups_it_depends_on() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text("utf-8"))
    jobs = workflow["jobs"]
    assert jobs["changes"]["outputs"] == {
        group: f"${{{{ steps.paths.outputs.{group} }}}}" for group in (*ci_changes.GROUPS, "heavy")
    } | {"cloud_matrix": "${{ steps.matrix.outputs.cloud_matrix }}"}
    python = "needs.changes.outputs.python == 'true'"
    dashboard = "needs.changes.outputs.dashboard == 'true'"
    infra = "needs.changes.outputs.infra == 'true'"
    heavy = "needs.changes.outputs.heavy == 'true'"
    expected = {
        "check": python,
        "tests": python,
        "agent": heavy,
        "dynamodb": heavy,
        "stores": heavy,
        "api": heavy,
        "container": f"{heavy} || {dashboard}",
        "dashboard": f"{heavy} || {dashboard}",
        "infra": infra,
        "pages": "needs.changes.outputs.pages == 'true'",
        "infra-latest": infra,
        "cloud": "needs.changes.outputs.cloud == 'true'",
        "lean": "needs.changes.outputs.lean == 'true'",
        "lean-mathlib": "needs.changes.outputs.lean == 'true'",
        "wheel": f"{python} || needs.changes.outputs.pages == 'true' || {dashboard} || {infra}",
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
        and path != ".github/workflows/ci.yml"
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


CLOUD_ONLY = ["packages/cloud/src/relay_cloud/up.py", "packages/cloud/tests/test_up_whole.py"]


@pytest.mark.parametrize(
    ("paths", "narrow", "expected"),
    [
        (CLOUD_ONLY, True, False),
        (CLOUD_ONLY, False, True),
        ([*CLOUD_ONLY, "README.md"], True, False),
        (["scripts/ci_cloud_tests.py", "scripts/tests/test_ci_cloud_groups.py"], True, False),
        ([*CLOUD_ONLY, "packages/store/src/relay_store/s3.py"], True, True),
        ([*CLOUD_ONLY, "uv.lock"], True, True),
        ([*CLOUD_ONLY, "scripts/package-api.sh"], True, True),
        ([*CLOUD_ONLY, "packages/cli/src/relay_cli/config.py"], True, True),
        ([*CLOUD_ONLY, "infra/platform/api.tf"], True, False),
        ([*CLOUD_ONLY, "infra/platform/worker.tf"], True, True),
        ([*CLOUD_ONLY, "Makefile"], True, True),
        ([*CLOUD_ONLY, ".github/workflows/ci.yml"], True, True),
        (["dashboard/src/views/runs.ts"], True, False),
        (["dashboard/src/views/runs.ts"], False, False),
        (["packages/store/src/relay_store/s3.py"], False, True),
        (["README.md"], True, False),
        ([], True, False),
    ],
)
def test_only_a_change_confined_to_the_leaf_turns_the_heavy_jobs_off(
    paths: list[str], narrow: bool, expected: bool
) -> None:
    assert ci_changes.heavy(paths, narrow) is expected
    if not narrow:
        assert ci_changes.heavy(paths) is ci_changes.needed(paths)["python"]


def test_the_heavy_line_follows_the_narrow_flag() -> None:
    def run(*flags: str) -> list[str]:
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "ci_changes.py"), *flags],
            input="packages/cloud/tests/test_up_whole.py\n",
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.splitlines()

    assert run()[-1] == "heavy=true"
    assert run("--narrow")[-1] == "heavy=false"
    assert run("--narrow")[:-1] == run()[:-1]


def test_only_a_pull_request_that_is_not_a_release_narrows_the_jobs() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["changes"]["steps"]
    env = next(step["env"] for step in steps if step.get("id") == "paths")
    assert env["NARROW"] == (
        "${{ github.event_name == 'pull_request' && !startsWith(github.head_ref, "
        "'release-please') && '--narrow' || '' }}"
    )
    script = next(step["run"] for step in steps if step.get("id") == "paths")
    assert script.count("python3 scripts/ci_changes.py $NARROW") == 2


def run_script(paths: list[str], *flags: str) -> dict[str, str]:
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ci_changes.py"), *flags],
        input="\n".join(paths),
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(line.split("=") for line in done.stdout.splitlines())


@pytest.mark.parametrize(
    "paths",
    [
        ["packages/store/src/relay_store/s3.py", "infra/relay/api.tf", "dashboard/src/app.ts"],
        ["images/lean/Dockerfile", "packages/cloud/tests/test_down.py"],
        [".github/workflows/ci.yml"],
    ],
)
def test_a_fast_run_turns_on_only_python_and_pages(paths: list[str]) -> None:
    full = run_script(paths)
    fast = run_script(paths, "--fast")
    assert full["python"] == "true"
    assert {name for name, on in fast.items() if on == "true"} <= {"python", "pages"}
    assert fast["python"] == full["python"]
    assert fast["pages"] == full["pages"]
    assert fast["heavy"] == "false"


@pytest.mark.parametrize(
    ("paths", "on"),
    [
        (["site/index.html"], {"pages"}),
        (["dashboard/src/app.ts", "infra/relay/api.tf"], set()),
        (["packages/cli/src/relay_cli/main.py"], {"python"}),
    ],
)
def test_a_fast_run_prints_exactly_the_fast_groups_its_paths_need(
    paths: list[str], on: set[str]
) -> None:
    printed = run_script(paths, "--fast")
    assert printed == {name: "true" if name in on else "false" for name in printed}
    assert set(printed) == {*ci_changes.GROUPS, "heavy"}


def test_only_a_push_asks_for_a_fast_run() -> None:
    steps = yaml.safe_load(WORKFLOW.read_text("utf-8"))["jobs"]["changes"]["steps"]
    step = next(step for step in steps if step.get("id") == "paths")
    assert step["env"]["FAST"] == "${{ github.event_name == 'push' && '--fast' || '' }}"
    assert step["run"].count("scripts/ci_changes.py $NARROW $FAST") == 2


def test_a_change_to_any_members_project_runs_the_cloud_jobs() -> None:
    members = {path.parent.name for path in ROOT.glob("packages/*/pyproject.toml")}
    assert members == set(ci_changes.MEMBERS)

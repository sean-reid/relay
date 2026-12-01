import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEXT = (ROOT / ".github" / "workflows" / "deploy.yml").read_text("utf-8")
WORKFLOW: dict[Any, Any] = yaml.safe_load(TEXT)
TRIGGERS: dict[str, Any] = WORKFLOW[True]
JOBS: dict[str, Any] = WORKFLOW["jobs"]
DEPLOY = JOBS["deploy"]
BUILD = JOBS["build"]
GATE = JOBS["gate"]
PIN = re.compile(r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")
KEY_NAMES = re.compile(r"access[-_]?key|secret[-_]?(access|key)|session[-_]?token", re.IGNORECASE)
ELIGIBLE = (
    "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main') "
    "|| (github.event_name == 'workflow_run' "
    "&& github.event.workflow_run.conclusion == 'success' "
    "&& github.event.workflow_run.event == 'push' "
    "&& github.event.workflow_run.head_branch == 'main' "
    "&& github.event.workflow_run.head_repository.full_name == github.repository)"
)
SHA = "${{ github.event.workflow_run.head_sha || github.sha }}"
GATED_SHA = "${{ needs.gate.outputs.sha }}"
ON = "vars.RELAY_DEPLOY == 'on'"
WORK = "(needs.gate.outputs.dashboard == 'true' || needs.gate.outputs.api == 'true')"


def norm(text: str) -> str:
    return " ".join(str(text).split())


def steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = job["steps"]
    return found


def uses(text: str) -> list[str]:
    return re.findall(r"^\s*-?\s*uses:\s*(\S+)", text, re.MULTILINE)


def checkouts(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in steps(job) if s.get("uses", "").startswith("actions/checkout@")]


def test_only_a_finished_ci_run_or_a_person_starts_a_deploy() -> None:
    assert set(TRIGGERS) == {"workflow_run", "workflow_dispatch"}
    assert TRIGGERS["workflow_run"] == {
        "workflows": ["CI"],
        "types": ["completed"],
        "branches": ["main"],
    }


@pytest.mark.parametrize("trigger", ["pull_request", "pull_request_target", "push", "schedule"])
def test_no_other_trigger_is_named_anywhere(trigger: str) -> None:
    assert not re.search(rf"^\s*{trigger}\s*:", TEXT, re.MULTILINE)


def test_the_gate_takes_only_successful_pushes_to_main_in_this_repository() -> None:
    assert norm(GATE["if"]) == ELIGIBLE


def test_ineligible_runs_wait_in_their_own_group() -> None:
    concurrency = WORKFLOW["concurrency"]
    assert concurrency["cancel-in-progress"] is False
    assert norm(concurrency["group"]) == (
        f"${{{{ ({ELIGIBLE}) && 'deploy' || format('deploy-skipped-{{0}}', github.run_id) }}}}"
    )


def test_build_and_deploy_wait_for_the_switch_and_for_something_to_publish() -> None:
    assert norm(BUILD["if"]) == f"{ON} && {WORK}"
    assert norm(DEPLOY["if"]) == f"{ON} && {WORK}"
    assert DEPLOY["needs"] == ["gate", "build"]
    assert "vars." not in norm(GATE["if"])


def test_the_deploy_job_runs_in_production_and_the_build_job_does_not() -> None:
    assert DEPLOY["environment"] == "production"
    assert "environment" not in BUILD
    assert "environment" not in GATE


def test_every_checkout_takes_the_gated_commit_and_keeps_no_credentials() -> None:
    found = [(name, step) for name, job in JOBS.items() for step in checkouts(job)]
    assert {name for name, _ in found} == {"gate", "build", "deploy"}
    for name, step in found:
        assert step["with"]["persist-credentials"] is False
        assert step["with"]["ref"] == (SHA if name == "gate" else GATED_SHA)


def test_id_token_write_appears_once_on_the_deploying_job() -> None:
    assert len(re.findall(r"id-token", TEXT)) == 1
    assert DEPLOY["permissions"] == {"id-token": "write", "contents": "read"}
    assert WORKFLOW["permissions"] == {}
    assert BUILD["permissions"] == {"contents": "read"}
    assert GATE["permissions"] == {"contents": "read", "actions": "read"}
    assert set(JOBS) == {"gate", "build", "deploy"}


def test_the_build_job_has_no_secrets_and_no_variables_beyond_the_gate() -> None:
    dumped = yaml.safe_dump(BUILD)
    assert "secrets." not in dumped
    assert "id-token" not in dumped
    assert "env" not in BUILD


def test_the_gate_reads_no_secrets() -> None:
    assert "secrets." not in yaml.safe_dump(GATE)


def test_no_step_takes_an_aws_key() -> None:
    assert not KEY_NAMES.search(TEXT)
    config = next(s for s in steps(DEPLOY) if "configure-aws-credentials" in s.get("uses", ""))
    assert set(config["with"]) <= {
        "role-to-assume",
        "aws-region",
        "role-session-name",
        "role-duration-seconds",
    }
    assert config["with"]["role-to-assume"] == "${{ secrets.RELAY_DEPLOY_ROLE_ARN }}"
    assert config["with"]["aws-region"] == "${{ vars.RELAY_AWS_REGION }}"


def test_no_secret_is_read_before_the_credentials_step_or_in_job_env() -> None:
    for job in JOBS.values():
        assert "secrets." not in yaml.safe_dump(job.get("env", {}))
    index = next(
        i for i, s in enumerate(steps(DEPLOY)) if "configure-aws-credentials" in s.get("uses", "")
    )
    assert "secrets." not in yaml.safe_dump(steps(DEPLOY)[:index])
    assert not re.search(r"secrets\.(?!RELAY_)", TEXT)


def test_no_run_body_interpolates_an_expression() -> None:
    for job in JOBS.values():
        for step in steps(job):
            assert "${{" not in step.get("run", "")


def test_every_action_is_pinned_by_commit_sha_with_its_version_noted() -> None:
    found = uses(TEXT)
    assert found
    assert all(PIN.match(use) for use in found)
    for line in TEXT.splitlines():
        if re.match(r"^\s*-?\s*uses:", line):
            assert re.search(r"# v\d+\.\d+\.\d+$", line)


def test_the_deploy_job_builds_nothing_and_runs_no_npm() -> None:
    scripts = "\n".join(s.get("run", "") for s in steps(DEPLOY))
    assert not re.search(r"\b(npm|npx|node|package-api)\b", scripts)
    assert not any(s.get("uses", "").startswith("actions/setup-node@") for s in steps(DEPLOY))
    assert "uv sync --locked --no-dev --no-install-workspace --package relay-store" in scripts
    assert all(
        "uv run --no-sync" in s["run"] for s in steps(DEPLOY) if "deploy_" in s.get("run", "")
    )


def test_the_deploy_job_downloads_what_the_build_job_uploads() -> None:
    up = {s["with"]["name"] for s in steps(BUILD) if s.get("uses", "").startswith("actions/upload")}
    down = {
        s["with"]["name"] for s in steps(DEPLOY) if s.get("uses", "").startswith("actions/download")
    }
    assert up == down == {"relay-api", "dashboard-dist"}
    for step in steps(BUILD):
        if step.get("uses", "").startswith("actions/upload"):
            assert step["with"]["retention-days"] == 1


def test_no_step_traces_commands_or_prints_the_settings() -> None:
    scripts = "\n".join(s.get("run", "") for job in JOBS.values() for s in steps(job))
    assert not re.search(r"set\s+-\w*x", scripts)
    assert not re.search(r"\b(cat|echo|tee|printenv|env)\b[^\n]*outputs\.json", scripts)
    assert "ACTIONS_STEP_DEBUG" not in TEXT


def test_a_failed_step_stops_the_rest() -> None:
    assert "continue-on-error" not in TEXT
    assert "always()" not in TEXT


def test_the_dashboard_is_checked_before_it_is_published() -> None:
    commands = [s["run"] for s in steps(DEPLOY) if "deploy_dashboard.py" in s.get("run", "")]
    assert len(commands) == 2
    assert "--dry-run" in commands[0]
    assert "--dry-run" not in commands[1]


def test_the_api_goes_out_checked_and_before_the_dashboard_that_calls_it() -> None:
    names = [s.get("name", "") for s in steps(DEPLOY)]
    assert names.index("deploy the API") < names.index("deploy the dashboard")
    api = next(s for s in steps(DEPLOY) if s.get("name") == "deploy the API")
    assert '--check-url "${API_URL%/}/health"' in api["run"]


def test_a_dispatch_for_a_commit_behind_main_fails_the_gate() -> None:
    script = next(s["run"] for s in steps(GATE) if s.get("id") == "decide")
    assert re.search(r'workflow_dispatch \]; then\s+echo "::error::\$SHA is not the tip', script)


FUNCTIONS = {
    "lifecycle": ("deploy the lifecycle function", "RELAY_LIFECYCLE_FUNCTION_NAME"),
    "notify": ("deploy the notify function", "RELAY_NOTIFY_FUNCTION_NAME"),
}


def function_step(which: str) -> dict[str, Any]:
    return next(s for s in steps(DEPLOY) if s.get("name") == FUNCTIONS[which][0])


def run_function_step(which: str, tmp_path: Path, function: str) -> tuple[int, str, str]:
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "uv").write_text('#!/bin/sh\necho "uv $*" >> "$CALLS"\n')
    (fake / "uv").chmod(0o755)
    calls = tmp_path / "calls"
    env = {"PATH": f"{fake}:/usr/bin:/bin", "FUNCTION": function, "CALLS": str(calls)}
    done = subprocess.run(
        ["bash", "-e", "-c", function_step(which)["run"]],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
    )
    return done.returncode, done.stdout, calls.read_text() if calls.exists() else ""


@pytest.mark.parametrize("which", ["lifecycle", "notify"])
def test_a_function_gets_the_api_zip_after_the_api_and_before_the_dashboard(which: str) -> None:
    name, secret = FUNCTIONS[which]
    names = [s.get("name", "") for s in steps(DEPLOY)]
    assert names.index("deploy the API") < names.index(name)
    assert names.index(name) < names.index("deploy the dashboard")
    step = function_step(which)
    assert step["if"] == "needs.gate.outputs.api == 'true'"
    assert step["env"] == {"FUNCTION": "${{ secrets." + secret + " }}"}
    assert "--check-url" not in step["run"]
    assert "--zip dist/relay-api.zip" in step["run"]


def test_the_notify_function_is_deployed_after_the_lifecycle_function() -> None:
    names = [s.get("name", "") for s in steps(DEPLOY)]
    assert names.index("deploy the lifecycle function") < names.index("deploy the notify function")


@pytest.mark.parametrize("which", ["lifecycle", "notify"])
def test_an_empty_function_name_says_so_and_succeeds(which: str, tmp_path: Path) -> None:
    code, out, calls = run_function_step(which, tmp_path, "")
    assert code == 0
    assert "::notice::" in out
    assert FUNCTIONS[which][1] in out
    assert "worker stack is off" in out
    assert calls == ""


@pytest.mark.parametrize("which", ["lifecycle", "notify"])
def test_a_named_function_is_deployed_with_the_same_zip(which: str, tmp_path: Path) -> None:
    code, _, calls = run_function_step(which, tmp_path, f"relay-{which}")
    assert code == 0
    assert calls == (
        "uv run --no-sync python scripts/deploy_api.py --zip dist/relay-api.zip "
        f"--function relay-{which}\n"
    )

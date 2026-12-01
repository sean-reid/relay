import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
TEXT = (WORKFLOWS / "deploy.yml").read_text("utf-8")
WORKFLOW: dict[Any, Any] = yaml.safe_load(TEXT)
TRIGGERS: dict[str, Any] = WORKFLOW[True]
JOBS: dict[str, Any] = WORKFLOW["jobs"]
DEPLOY = JOBS["deploy"]
PIN = re.compile(r"^[\w.-]+/[\w.-]+@v\d+$")
KEY_NAMES = re.compile(r"access[-_]?key|secret[-_]?(access|key)|session[-_]?token", re.IGNORECASE)


def steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = job["steps"]
    return found


def uses(text: str) -> list[str]:
    return re.findall(r"^\s*-?\s*uses:\s*(\S+)", text, re.MULTILINE)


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
    condition = " ".join(JOBS["gate"]["if"].split())
    for fact in (
        "github.ref == 'refs/heads/main'",
        "github.event.workflow_run.conclusion == 'success'",
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.head_branch == 'main'",
        "github.event.workflow_run.head_repository.full_name == github.repository",
    ):
        assert fact in condition


def test_the_deploy_job_runs_in_production_and_only_after_the_gate() -> None:
    assert DEPLOY["environment"] == "production"
    assert DEPLOY["needs"] == "gate"


def test_both_checkouts_take_the_commit_ci_passed() -> None:
    gate = next(s for s in steps(JOBS["gate"]) if s.get("uses", "").startswith("actions/checkout"))
    deploy = next(s for s in steps(DEPLOY) if s.get("uses", "").startswith("actions/checkout"))
    assert gate["with"]["ref"] == "${{ github.event.workflow_run.head_sha || github.sha }}"
    assert deploy["with"]["ref"] == "${{ needs.gate.outputs.sha }}"
    assert gate["with"]["persist-credentials"] is False
    assert deploy["with"]["persist-credentials"] is False


def test_id_token_write_appears_once_on_the_deploying_job() -> None:
    assert len(re.findall(r"id-token", TEXT)) == 1
    assert DEPLOY["permissions"] == {"id-token": "write", "contents": "read"}
    assert WORKFLOW["permissions"] == {}


def test_no_other_job_can_write() -> None:
    gate = JOBS["gate"]["permissions"]
    assert set(JOBS) == {"gate", "deploy"}
    assert gate == {"contents": "read", "actions": "read"}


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


def test_secrets_are_read_only_by_the_deploy_job() -> None:
    assert "secrets." not in yaml.safe_dump(JOBS["gate"])
    assert "secrets." in yaml.safe_dump(DEPLOY)
    assert not re.search(r"secrets\.(?!RELAY_)", TEXT)


def test_every_action_is_pinned_the_way_ci_pins_them() -> None:
    found = uses(TEXT)
    assert found
    assert all(PIN.match(use) for use in found)
    ci = {use.split("@")[0]: use for use in uses((WORKFLOWS / "ci.yml").read_text("utf-8"))}
    for use in found:
        name = use.split("@")[0]
        if name in ci:
            assert use == ci[name]


def test_no_step_traces_commands_or_prints_the_settings() -> None:
    scripts = "\n".join(s.get("run", "") for job in JOBS.values() for s in steps(job))
    assert not re.search(r"set\s+-\w*x", scripts)
    assert not re.search(r"\b(cat|echo|tee|printenv|env)\b[^\n]*outputs\.json", scripts)
    assert "ACTIONS_STEP_DEBUG" not in TEXT


def test_deploys_never_overlap_and_are_never_cancelled_midway() -> None:
    assert WORKFLOW["concurrency"] == {"group": "deploy", "cancel-in-progress": False}


def test_the_dashboard_is_checked_before_it_is_published() -> None:
    commands = [s["run"] for s in steps(DEPLOY) if "deploy_dashboard.py" in s.get("run", "")]
    assert len(commands) == 2
    assert "--dry-run" in commands[0]
    assert "--dry-run" not in commands[1]


def test_the_api_goes_out_before_the_dashboard_that_calls_it() -> None:
    names = [s.get("name", "") for s in steps(DEPLOY)]
    assert names.index("deploy the API") < names.index("deploy the dashboard")

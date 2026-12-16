"""A held-out check made by init, run by the controller on a real process, shows the worker no text it printed."""

from pathlib import Path
from typing import Any

import yaml
from handoff_support import handoff_of

from relay_controller.checks import LOCAL, run_check
from relay_domain.acceptance import CheckOutcome
from repo_fixture import Repo

SECRET = "expected total is 4242 for the hidden case"
SPEC: dict[str, Any] = {
    "brief": "brief.md",
    "checks": [
        {
            "id": "hidden",
            "argv": ["sh", "hidden/check.sh"],
            "timeout_seconds": 30,
            "held_out": "held",
            "feedback_pattern": "expected total.*",
        }
    ],
    "tasks": [
        {
            "id": "api",
            "kind": "code",
            "goal": "Make the hidden check pass.",
            "writable_paths": ["src/**"],
            "checks": ["hidden"],
        }
    ],
}


def spec_at(tmp_path: Path) -> Path:
    held = tmp_path / "spec" / "held" / "hidden"
    held.mkdir(parents=True)
    (held / "check.sh").write_text(f"cat hidden/check.sh\necho '{SECRET}'\nexit 1\n")
    (tmp_path / "spec" / "brief.md").write_text("# Goal\n\nMake it pass.\n")
    check: dict[str, Any] = {
        **SPEC["checks"][0],
        "feedback_shows_output": True,
    }
    path = tmp_path / "spec" / "spec.yaml"
    path.write_text(yaml.safe_dump(SPEC | {"checks": [check]}, sort_keys=False))
    return path


def test_a_held_out_check_that_asks_to_show_output_and_prints_its_own_file_leaks_nothing(
    tmp_path: Path, repo: Repo
) -> None:
    _, handoff = handoff_of(tmp_path, repo, spec_at(tmp_path))
    check = handoff.acceptance.checks[0]
    found = run_check(
        check, repo.root, "c" * 40, tmp_path / "run", "evidence", LOCAL, handoff.held_out
    )
    assert found.outcome is CheckOutcome.FAILED
    assert found.detail == "held-out check hidden failed\nno test name could be read"
    assert found.output is not None
    assert SECRET not in found.detail
    assert SECRET in (tmp_path / "run" / found.output).read_text()

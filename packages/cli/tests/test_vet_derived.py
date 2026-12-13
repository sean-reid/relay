"""Requirements covered by the checks init derives from a document or a Lean proof."""

import json
from pathlib import Path
from typing import Any

from test_init import origin as origin
from test_init import run_init
from test_init_lean import lean_repo, proof_task
from test_init_writing import acceptance_of, writing_repo, writing_task
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.main import main as controller
from repo_fixture import Repo

runner = CliRunner()
REQUIREMENTS = [{"id": "guide-exists", "text": "A guide explains the queue."}]


def agentctl(*arguments: str) -> tuple[int, str]:
    done = runner.invoke(app, list(arguments))
    return done.exit_code, done.output


def vetted_flags(out: Path, repo: Repo) -> list[str]:
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    assert controller(["vet", str(out)]) == 0
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output
    found: list[str] = json.loads(
        agentctl("review", str(out), "--repo", str(repo.root), "--json")[1]
    )["vetting"]["flags"]
    return found


def test_a_document_task_covers_a_requirement_through_its_derived_checks(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(
        tmp_path,
        writing_repo(origin),
        requirements=REQUIREMENTS,
        tasks=[writing_task(covers=["guide-exists"])],
        checks=[],
    )
    assert result.problems == []
    derived = acceptance_of(out)
    assert derived
    assert all(item["covers"] == ["guide-exists"] for item in derived.values())
    assert vetted_flags(out, origin) == []


def test_a_document_task_that_covers_nothing_leaves_its_checks_untraced(
    origin: Repo, tmp_path: Path
) -> None:
    out, _ = run_init(
        tmp_path,
        writing_repo(origin),
        requirements=REQUIREMENTS,
        tasks=[writing_task()],
        checks=[],
    )
    flags = vetted_flags(out, origin)
    assert "requirement guide-exists has no check that covers it" in flags
    assert any("covers no requirement" in item for item in flags)


def test_a_lean_task_covers_a_requirement_through_its_derived_checks(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(
        tmp_path,
        lean_repo(origin),
        requirements=[{"id": "even-add", "text": "The sum of two even numbers is even."}],
        tasks=[proof_task(covers=["even-add"])],
        checks=[],
    )
    assert result.problems == []
    derived = acceptance_of(out)
    assert len(derived) == 4
    assert vetted_flags(out, origin) == []


def test_covers_on_a_task_with_an_unknown_requirement_or_no_derived_checks_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    for tasks, text in (
        ([writing_task(covers=["nope"])], "task guide covers the unknown requirement nope"),
        (
            [
                {
                    "id": "api",
                    "kind": "code",
                    "goal": "g",
                    "writable_paths": ["a/**"],
                    "checks": ["has-reach"],
                    "covers": ["guide-exists"],
                }
            ],
            "covers on a task is for the checks init derives",
        ),
    ):
        spec: dict[str, Any] = {"requirements": REQUIREMENTS, "tasks": tasks}
        _, result = run_init(tmp_path / text[:8], writing_repo(origin), checks=[], **spec)
        assert any(text in problem for problem in result.problems)

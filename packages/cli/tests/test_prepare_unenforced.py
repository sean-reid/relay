import json
from pathlib import Path

import pytest
import yaml

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_domain.acceptance import CheckAdapter
from repo_fixture import Repo

UNENFORCED = ("execution.", "acceptance.", "policy.")


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def unenforced(warnings: list[str]) -> list[str]:
    return [warning for warning in warnings if warning.startswith(UNENFORCED)]


def use_adapter(handoff: Path, check_id: str, adapter: CheckAdapter) -> None:
    path = handoff / "acceptance.json"
    data = json.loads(path.read_text())
    check = next(item for item in data["checks"] if item["id"] == check_id)
    check["adapter"] = adapter.value
    check.pop("argv", None)
    path.write_text(json.dumps(data))


def test_the_reference_handoff_warns_for_the_values_it_sets_that_do_nothing(
    repo: Repo, handoff: Path
) -> None:
    result = prepare(handoff, repo.root)
    assert result.ready
    assert unenforced(result.warnings) == [
        "execution.max_parallel_tasks is 2, but tasks run one at a time",
        "policy.publication is auto_merge_after_checks, but nothing merges; "
        "it behaves as pull_request_only",
    ]
    report = json.loads((handoff / "preflight.json").read_text())
    assert unenforced(report["warnings"]) == unenforced(result.warnings)
    assert "policy.publication is auto_merge_after_checks" in (handoff / "preflight.md").read_text()


@pytest.mark.parametrize("name", ["require_all_tasks", "require_integrated_candidate_checks"])
def test_a_requirement_set_to_false_warns_that_it_applies_anyway(
    repo: Repo, handoff: Path, name: str
) -> None:
    edit(handoff / "run.yaml", f"{name}: true", f"{name}: false")
    result = prepare(handoff, repo.root)
    assert result.ready
    assert f"acceptance.{name} is false, but the requirement applies anyway" in result.warnings


def test_a_project_profile_nothing_uses_warns_that_it_selects_nothing(
    repo: Repo, handoff: Path
) -> None:
    edit(handoff / "run.yaml", "personal-standard@1", "strict-review@2")
    result = prepare(handoff, repo.root)
    assert result.ready
    assert (
        "policy.project_profile is strict-review@2, "
        "but the name selects nothing and changes no behaviour"
    ) in result.warnings


def test_a_sandbox_deployment_profile_warns_that_it_selects_nothing(
    repo: Repo, handoff: Path
) -> None:
    edit(
        handoff / "run.yaml",
        "sandbox_deployment_profile: null",
        "sandbox_deployment_profile: lab@1",
    )
    result = prepare(handoff, repo.root)
    assert result.ready
    assert (
        "policy.sandbox_deployment_profile is lab@1, "
        "but the name selects nothing and changes no behaviour"
    ) in result.warnings


@pytest.mark.parametrize("adapter", [CheckAdapter.DOCUMENT_BUILD, CheckAdapter.CLAIM_MAP])
def test_a_check_with_no_executor_makes_the_handoff_not_ready(
    repo: Repo, handoff: Path, adapter: CheckAdapter
) -> None:
    use_adapter(handoff, "docs-build", adapter)
    result = prepare(handoff, repo.root)
    assert not result.ready
    assert result.problems == [
        f"check docs-build uses the {adapter.value} adapter, which nothing can run; "
        "use a command check"
    ]
    report = json.loads((handoff / "preflight.json").read_text())
    assert (report["ready"], report["problems"]) == (False, result.problems)
    assert not (handoff / "bundle.json").exists()


def test_a_handoff_written_by_init_has_none_of_these_warnings(tmp_path: Path, repo: Repo) -> None:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    directory = tmp_path / "spec"
    directory.mkdir()
    (directory / "brief.md").write_text("# Goal\n\nShip it.\n")
    check = {
        "id": "has-reach",
        "argv": ["grep", "-q", "reach", "src/lib.rs"],
        "timeout_seconds": 30,
    }
    task = {
        "id": "api",
        "kind": "code",
        "goal": "Do the api work.",
        "writable_paths": ["api/**"],
        "checks": ["has-reach"],
    }
    spec = directory / "spec.yaml"
    spec.write_text(yaml.safe_dump({"brief": "brief.md", "tasks": [task], "checks": [check]}))
    out = tmp_path / "handoff"
    result = initialize(spec, out, repo.root)
    assert result.problems == []
    assert unenforced(result.warnings) == []
    prepared = prepare(out, repo.root)
    assert prepared.problems == []
    assert unenforced(prepared.warnings) == []

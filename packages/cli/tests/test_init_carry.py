"""The carry map of a spec is checked as the manifest would check it, and written as it says."""

from pathlib import Path

import pytest
from test_init import manifest_of, origin, run_init, task

from relay_cli.init_spec import HandoffSpec
from relay_domain.manifest import MAX_CARRY
from repo_fixture import Repo

__all__ = ["origin"]

TWO = [task("api"), task("console")]


def test_a_carry_map_is_written_to_run_yaml_and_an_empty_one_leaves_it_out(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, tasks=TWO, carry={"console": "cli"})
    assert result.problems == []
    assert manifest_of(out).carry == {"console": "cli"}
    assert "carry:" in (out / "run.yaml").read_text()

    plain, again = run_init(tmp_path / "plain", origin, tasks=TWO, carry={})
    assert again.problems == []
    assert "carry" not in (plain / "run.yaml").read_text()
    none, found = run_init(tmp_path / "none", origin, tasks=TWO)
    assert found.problems == []
    assert (none / "run.yaml").read_bytes() == (plain / "run.yaml").read_bytes()


def test_a_key_that_is_not_a_task_is_refused_with_the_manifests_words(
    origin: Repo, tmp_path: Path
) -> None:
    _, result = run_init(tmp_path, origin, tasks=TWO, carry={"missing": "cli", "ghost": "api"})
    assert any("carry names unknown tasks: ghost, missing" in item for item in result.problems)


def test_one_earlier_task_mapped_twice_is_refused(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, tasks=TWO, carry={"api": "cli", "console": "cli"})
    assert any("carry takes one earlier task over into two" in item for item in result.problems)


def test_a_map_past_the_limit_is_refused() -> None:
    many = {f"task-{n}": f"old-{n}" for n in range(MAX_CARRY + 1)}
    with pytest.raises(ValueError, match="at most"):
        HandoffSpec.model_validate({"brief": "b.md", "tasks": [task()], "carry": many})

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from relay_cli.init import (
    Initialized,
    budget_block,
    initialize,
    overlap_problems,
    paths_overlap,
    repository_name,
)
from relay_cli.init_spec import TaskSpec, Tier, environment, route_policy
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.environments import LEAN, SHELL
from relay_domain.loading import load_json, load_yaml
from relay_domain.manifest import RunManifest, TaskKind
from relay_domain.routes import GROUNDED_WRITING, SMALL_CODE, STANDARD_CODE, TOP_CODE
from repo_fixture import Repo

LOCAL_SLICE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice"
CHECK = {"id": "has-reach", "argv": ["grep", "-q", "reach", "src/lib.rs"], "timeout_seconds": 30}


@pytest.fixture
def origin(repo: Repo) -> Repo:
    repo.git("remote", "add", "origin", "git@github.com:acme/project.git")
    return repo


def task(name: str = "api", **fields: Any) -> dict[str, Any]:
    return {
        "id": name,
        "kind": "code",
        "goal": f"Do the {name} work.",
        "writable_paths": [f"{name}/**"],
        "checks": ["has-reach"],
    } | fields


def write_spec(directory: Path, **fields: Any) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "brief.md").write_text("# Goal\n\nShip it.\n")
    spec = {"brief": "brief.md", "tasks": [task()], "checks": [CHECK]} | fields
    path = directory / "spec.yaml"
    path.write_text(yaml.safe_dump(spec, sort_keys=False))
    return path


def run_init(tmp_path: Path, repo: Repo, **fields: Any) -> tuple[Path, Initialized]:
    out = tmp_path / "handoff"
    return out, initialize(write_spec(tmp_path / "spec", **fields), out, repo.root)


def manifest_of(out: Path) -> RunManifest:
    return RunManifest.model_validate(load_yaml((out / "run.yaml").read_text()))


def specs_of(tasks: list[dict[str, Any]]) -> tuple[TaskSpec, ...]:
    return tuple(TaskSpec.model_validate(item) for item in tasks)


def test_a_one_task_spec_gives_a_handoff_prepare_accepts(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert sorted(path.name for path in out.iterdir()) == [
        "acceptance.json",
        "brief.md",
        "context.json",
        "decisions.jsonl",
        "run.yaml",
    ]
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.ready
    manifest = manifest_of(out)
    assert manifest.project_id == "project"
    assert manifest.source.repository == "acme/project"
    assert manifest.source.commit == origin.git("rev-parse", "HEAD")
    assert manifest.source.target_branch == "main"
    assert manifest.policy.publication.value == "on_request"
    assert manifest.policy.project_profile == "personal-standard@1"
    assert manifest.execution.deadline_hours == 168
    assert (out / "decisions.jsonl").read_bytes() == b""
    assert (out / "brief.md").read_text() == "# Goal\n\nShip it.\n"


def test_the_command_writes_the_handoff_and_prints_the_next_step(
    origin: Repo, tmp_path: Path
) -> None:
    spec = write_spec(tmp_path / "spec")
    out = tmp_path / "handoff"
    arguments = ["init", str(spec), "--out", str(out), "--repo", str(origin.root)]
    done = CliRunner().invoke(app, arguments)
    assert done.exit_code == 0, done.output
    assert f"agentctl prepare {out}" in done.output
    refused = CliRunner().invoke(app, arguments)
    assert refused.exit_code == 1
    assert "problem: " in refused.output


def test_the_help_text_says_what_the_command_does() -> None:
    done = CliRunner().invoke(app, ["init", "--help"])
    assert done.exit_code == 0
    assert "Write a handoff directory from a spec" in done.output
    assert "--out" in done.output
    assert "--force" in done.output


def test_a_spec_that_states_the_local_slice_gives_its_manifests(
    origin: Repo, tmp_path: Path
) -> None:
    fixture = load_yaml((LOCAL_SLICE / "run.yaml").read_text())
    checks = load_json((LOCAL_SLICE / "acceptance.json").read_text())["checks"]
    spec = {
        "project_id": fixture["project_id"],
        "target_branch": fixture["source"]["target_branch"],
        "publication": fixture["policy"]["publication"],
        "deadline_hours": fixture["execution"]["deadline_hours"],
        "checks": [
            {"id": c["id"], "argv": c["argv"], "timeout_seconds": c["timeout_seconds"]}
            for c in checks
        ],
        "tasks": [
            {
                "id": t["id"],
                "kind": t["kind"],
                "goal": t["goal"],
                "writable_paths": t["writable_paths"],
                "checks": t["acceptance_checks"],
                "tier": "standard",
                "budget_usd": t["model_budget_usd"],
                "depends_on": t.get("depends_on", []),
            }
            for t in fixture["tasks"]
        ],
    }
    out, result = run_init(tmp_path, origin, **spec)
    assert result.problems == []

    made = load_yaml((out / "run.yaml").read_text())
    for key in ("project_id", "brief", "context", "policy", "tasks", "acceptance"):
        assert made[key] == fixture[key], key
    assert made["source"]["target_branch"] == fixture["source"]["target_branch"]
    assert made["execution"]["deadline_hours"] == fixture["execution"]["deadline_hours"]
    assert AcceptanceManifest.model_validate(
        load_json((out / "acceptance.json").read_text())
    ) == AcceptanceManifest.model_validate(load_json((LOCAL_SLICE / "acceptance.json").read_text()))
    assert made["source"]["repository"] == "acme/project"
    assert made["budget"] != fixture["budget"]


@pytest.mark.parametrize(
    ("tiers", "model", "reserve", "total"),
    [
        (["small"], "1.20", "0.20", "3.20"),
        (["small", "standard"], "4.80", "0.80", "6.80"),
        (["small", "small", "standard", "standard", "top"], "24.00", "4.00", "26.00"),
    ],
)
def test_budgets_follow_the_tiers_to_the_cent(
    origin: Repo, tmp_path: Path, tiers: list[str], model: str, reserve: str, total: str
) -> None:
    tasks = [task(f"t{n}", tier=tier) for n, tier in enumerate(tiers)]
    out, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    budget = manifest_of(out).budget
    assert (
        str(budget.model_usd),
        str(budget.verification_model_reserve_usd),
        str(budget.total_usd),
    ) == (model, reserve, total)
    assert (budget.compute_usd, budget.other_usd) == (Decimal("0.50"), Decimal("0.50"))
    assert prepare(out, origin.root).ready


def test_the_reserve_rounds_half_up_to_the_cent() -> None:
    assert budget_block([Decimal("0.33")]) == {
        "total_usd": "2.40",
        "model_usd": "0.40",
        "compute_usd": "0.50",
        "other_usd": "0.50",
        "verification_model_reserve_usd": "0.07",
    }
    assert budget_block([Decimal("0.125")])["verification_model_reserve_usd"] == "0.03"


def test_a_stated_task_budget_replaces_the_tier_default(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(tier="top", budget_usd="5.50")])
    assert result.problems == []
    assert manifest_of(out).tasks[0].model_budget_usd == Decimal("5.50")
    assert str(manifest_of(out).budget.verification_model_reserve_usd) == "1.10"


@pytest.mark.parametrize(
    ("kind", "tier", "policy", "env"),
    [
        (TaskKind.CODE, Tier.SMALL, SMALL_CODE, SHELL),
        (TaskKind.CODE, Tier.STANDARD, STANDARD_CODE, SHELL),
        (TaskKind.CODE, Tier.TOP, TOP_CODE, SHELL),
        (TaskKind.LEAN_PROOF, Tier.SMALL, SMALL_CODE, LEAN),
        (TaskKind.LEAN_PROOF, Tier.STANDARD, STANDARD_CODE, LEAN),
        (TaskKind.LEAN_PROOF, Tier.TOP, TOP_CODE, LEAN),
        (TaskKind.DOCUMENTATION, Tier.SMALL, GROUNDED_WRITING, SHELL),
        (TaskKind.DOCUMENTATION, Tier.TOP, GROUNDED_WRITING, SHELL),
    ],
)
def test_a_tier_and_kind_choose_the_route_policy_and_environment(
    kind: TaskKind, tier: Tier, policy: str, env: str
) -> None:
    assert (route_policy(kind, tier), environment(kind)) == (policy, env)


def test_the_written_tasks_carry_their_route_policies(origin: Repo, tmp_path: Path) -> None:
    tasks = [
        task("a", tier="standard"),
        task("b", kind="documentation", tier="top", depends_on=["a"]),
        task("c", tier="top"),
    ]
    out, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    assert [t.route_policy for t in manifest_of(out).tasks] == [
        STANDARD_CODE,
        GROUNDED_WRITING,
        TOP_CODE,
    ]
    assert manifest_of(out).execution.max_parallel_tasks == 2


def test_the_same_spec_twice_gives_identical_bytes(origin: Repo, tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec", tasks=[task("a", context=["src/lib.rs"]), task("b")])
    first, second = tmp_path / "one", tmp_path / "two"
    assert initialize(spec, first, origin.root).problems == []
    assert initialize(spec, second, origin.root).problems == []
    names = sorted(path.name for path in first.iterdir())
    assert names == sorted(path.name for path in second.iterdir())
    for name in names:
        assert (first / name).read_bytes() == (second / name).read_bytes()
    assert initialize(spec, first, origin.root, force=True).problems == []
    assert (first / "run.yaml").read_bytes() == (second / "run.yaml").read_bytes()


def test_context_is_hashed_at_head(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(context=["src/lib.rs", "README.md"])])
    assert result.problems == []
    context = json.loads((out / "context.json").read_text())
    entries = context["tasks"]["api"]
    assert [entry["path"] for entry in entries] == ["src/lib.rs", "README.md"]
    assert entries[0]["sha256"] == hashlib.sha256(b"pub fn reach() {}\n").hexdigest()
    assert prepare(out, origin.root).ready


def test_a_non_empty_directory_is_refused_unless_forced(origin: Repo, tmp_path: Path) -> None:
    out = tmp_path / "handoff"
    out.mkdir()
    (out / "notes.txt").write_text("mine\n")
    spec = write_spec(tmp_path / "spec")
    refused = initialize(spec, out, origin.root)
    assert refused.problems == [
        f"{out} is not empty; pass --force to replace the files init writes"
    ]
    assert not (out / "run.yaml").exists()
    forced = initialize(spec, out, origin.root, force=True)
    assert forced.problems == []
    assert (out / "notes.txt").read_text() == "mine\n"
    assert (out / "run.yaml").is_file()


def test_an_unknown_tier_is_refused(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(tier="huge")])
    assert any("tier" in problem for problem in result.problems)
    assert not out.exists()


@pytest.mark.parametrize(
    ("extra", "named"),
    [
        ({"held_out": "heldout"}, "held-out files"),
        ({"kind": "lean_build"}, "Lean checks"),
        ({"kind": "lean_challenge"}, "Lean checks"),
        ({"kind": "mystery"}, "unknown check kind"),
    ],
)
def test_checks_beyond_commands_are_refused_by_name(
    origin: Repo, tmp_path: Path, extra: dict[str, Any], named: str
) -> None:
    out, result = run_init(tmp_path, origin, checks=[CHECK | extra])
    assert len(result.problems) == 1
    assert named in result.problems[0]
    assert not out.exists()


def test_a_proof_task_is_refused(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, tasks=[task(kind="lean_proof")])
    assert any("proof tasks" in problem for problem in result.problems)


def test_tasks_that_may_write_the_same_files_are_refused(origin: Repo, tmp_path: Path) -> None:
    tasks = [task("a", writable_paths=["src/**"]), task("b", writable_paths=["src/lib/*.rs"])]
    out, result = run_init(tmp_path, origin, tasks=tasks)
    assert len(result.problems) == 1
    assert "tasks a and b" in result.problems[0]
    assert not out.exists()


def test_dependent_tasks_may_share_paths(origin: Repo, tmp_path: Path) -> None:
    tasks = [
        task("a", writable_paths=["src/**"]),
        task("b", writable_paths=["src/**"], depends_on=["a"]),
        task("c", writable_paths=["src/**"], depends_on=["b"]),
    ]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    assert overlap_problems(specs_of(tasks)) == []
    siblings = [task("a"), task("b", depends_on=["a"]), task("c", depends_on=["a"])]
    shared = [item | {"writable_paths": ["src/**"]} for item in siblings]
    assert len(overlap_problems(specs_of(shared))) == 1


@pytest.mark.parametrize(
    ("first", "second", "overlap"),
    [
        ("src/**", "src/a/b.py", True),
        ("src/**", "docs/**", False),
        ("src/*.py", "src/a.py", True),
        ("src/*.py", "src/a.rs", False),
        ("src/a", "src/a/b", True),
        ("src/*.py", "src/**", True),
        ("a/b", "a/c", False),
        ("**", "x/y", True),
    ],
)
def test_writable_patterns_overlap_when_they_can_meet(
    first: str, second: str, overlap: bool
) -> None:
    assert paths_overlap(first, second) is overlap
    assert paths_overlap(second, first) is overlap


def test_a_context_path_missing_at_head_is_refused(origin: Repo, tmp_path: Path) -> None:
    origin.write("later.txt", "new\n")
    out, result = run_init(tmp_path, origin, tasks=[task(context=["later.txt", "nope.rs"])])
    assert result.problems == [
        "task api: context path later.txt does not exist at HEAD",
        "task api: context path nope.rs does not exist at HEAD",
    ]
    assert not out.exists()


def test_a_secret_is_never_context(origin: Repo, tmp_path: Path) -> None:
    origin.write(".env", "TOKEN=x\n")
    origin.commit("add env")
    _, result = run_init(tmp_path, origin, tasks=[task(context=[".env"])])
    assert result.problems == ["task api: .env looks like a secret, not context"]


def test_a_checkout_without_origin_is_refused(repo: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, repo)
    assert result.problems == ["the checkout has no origin remote to take the repository from"]
    assert not out.exists()


def test_problems_the_validators_find_are_reported_after_writing(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(checks=["missing"])])
    assert result.written
    assert result.problems == ["task api requires undefined checks: missing"]
    assert (out / "run.yaml").is_file()


@pytest.mark.parametrize(
    ("remote", "name"),
    [
        ("git@github.com:acme/project.git", "acme/project"),
        ("https://github.com/acme/project", "acme/project"),
        ("git@github-personal:sean-reid/relay.git", "sean-reid/relay"),
        ("ssh://git@github.com/acme/project.git/", "acme/project"),
        ("project", None),
    ],
)
def test_the_repository_comes_from_the_remote(remote: str, name: str | None) -> None:
    assert repository_name(remote) == name

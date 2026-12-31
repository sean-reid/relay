import copy
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from policy_fixture import on_current_policies
from typer.testing import CliRunner

from relay_cli.init import (
    Initialized,
    budget_block,
    initialize,
    overlap_problems,
    paths_overlap,
)
from relay_cli.init_spec import TaskSpec, Tier, environment, route_policy
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_cli.repository import repository_name
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.loading import load_json, load_yaml
from relay_domain.manifest import RunManifest, TaskKind
from repo_fixture import Repo

LOCAL_SLICE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice"
CHECK = {"id": "has-reach", "argv": ["grep", "-q", "reach", "src/lib.rs"], "timeout_seconds": 30}


@pytest.fixture
def origin(repo: Repo) -> Repo:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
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
        "attachments",
        "authoring-state.json",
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
    plain = re.sub(r"\x1b\[[0-9;]*m", "", done.output)
    assert "Write a handoff directory from a spec" in plain
    assert "--out" in plain
    assert "--force" in plain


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
        assert made[key] == on_current_policies(fixture)[key], key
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
        (TaskKind.CODE, Tier.SMALL, "small-code@2", "shell@project"),
        (TaskKind.CODE, Tier.STANDARD, "standard-code@2", "shell@project"),
        (TaskKind.CODE, Tier.TOP, "top-code@2", "shell@project"),
        (TaskKind.LEAN_PROOF, Tier.SMALL, "small-code@2", "lean@4.36.0"),
        (TaskKind.LEAN_PROOF, Tier.STANDARD, "standard-code@2", "lean@4.36.0"),
        (TaskKind.LEAN_PROOF, Tier.TOP, "top-code@2", "lean@4.36.0"),
        (TaskKind.DOCUMENTATION, Tier.SMALL, "grounded-writing@2", "shell@project"),
        (TaskKind.DOCUMENTATION, Tier.TOP, "grounded-writing@2", "shell@project"),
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
        "standard-code@2",
        "grounded-writing@2",
        "top-code@2",
    ]
    assert manifest_of(out).execution.max_parallel_tasks == 1


def test_the_same_spec_twice_gives_identical_bytes(origin: Repo, tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec", tasks=[task("a", context=["src/lib.rs"]), task("b")])
    first, second = tmp_path / "one", tmp_path / "two"
    assert initialize(spec, first, origin.root).problems == []
    assert initialize(spec, second, origin.root).problems == []
    names = sorted(path.relative_to(first) for path in first.rglob("*") if path.is_file())
    assert names == sorted(path.relative_to(second) for path in second.rglob("*") if path.is_file())
    for name in names:
        if name.name != "authoring-state.json":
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
        ({"kind": "lean_build"}, "Lean checks are derived"),
        ({"kind": "lean_challenge"}, "Lean checks are derived"),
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


def test_a_proof_task_without_its_file_and_theorem_is_refused(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, tasks=[task(kind="lean_proof")])
    assert any("needs proof_file and theorem" in problem for problem in result.problems)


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


def test_dependent_code_tasks_that_share_paths_draw_a_warning(origin: Repo, tmp_path: Path) -> None:
    tasks = [
        task("a", writable_paths=["src/**"]),
        task("b", writable_paths=["src/lib.py"], depends_on=["a"]),
        task("c", writable_paths=["docs/**"], depends_on=["b"]),
    ]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    shared = [w for w in result.warnings if "may both write" in w]
    assert len(shared) == 1
    assert shared[0].startswith("tasks a and b may both write src/lib.py")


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
        ("a+b", "aab", False),
        ("a+b", "a+b", True),
        ("a|b*", "a", False),
        ("a|b*", "a|bcd", True),
        ("(*", "(x", True),
        ("(*", "x", False),
    ],
)
def test_writable_patterns_overlap_by_literal_text_and_wildcards_only(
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
    repo.git("remote", "remove", "origin")
    out, result = run_init(tmp_path, repo)
    assert result.problems == ["the checkout has no origin remote to take the repository from"]
    assert not out.exists()


def test_a_bundle_the_validators_reject_leaves_the_directory_alone(
    origin: Repo, tmp_path: Path
) -> None:
    spec = write_spec(tmp_path / "spec", tasks=[task()])
    out = tmp_path / "handoff"
    assert initialize(spec, out, origin.root).problems == []
    before = {str(path): path.read_bytes() for path in out.rglob("*") if path.is_file()}
    bad = write_spec(tmp_path / "spec", tasks=[task(writable_paths=[".github/**"])])
    result = initialize(bad, out, origin.root, force=True)
    assert result.problems == [
        "every writable path of task api is reserved, so it could write nothing"
    ]
    assert not result.written
    assert {str(path): path.read_bytes() for path in out.rglob("*") if path.is_file()} == before
    fresh = tmp_path / "fresh"
    assert initialize(bad, fresh, origin.root).problems == result.problems
    assert not fresh.exists()
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".init-")]


def test_the_staging_directory_is_removed_when_a_move_fails(
    origin: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(source: Any, target: Any) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr("relay_cli.init.os.replace", fail)
    with pytest.raises(OSError, match="disk gone"):
        initialize(write_spec(tmp_path / "spec"), tmp_path / "handoff", origin.root)
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".init-")]


def test_force_refuses_a_symlinked_out_directory(origin: Repo, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = tmp_path / "handoff"
    out.symlink_to(elsewhere)
    result = initialize(write_spec(tmp_path / "spec"), out, origin.root, force=True)
    assert result.problems == [f"{out} is a symlink"]
    assert list(elsewhere.iterdir()) == []


def test_force_refuses_a_symlinked_target_file(origin: Repo, tmp_path: Path) -> None:
    secret = tmp_path / "victim.txt"
    secret.write_text("keep\n")
    out = tmp_path / "handoff"
    out.mkdir()
    (out / "run.yaml").symlink_to(secret)
    result = initialize(write_spec(tmp_path / "spec"), out, origin.root, force=True)
    assert result.problems == [f"{out / 'run.yaml'} is a symlink or not a regular file"]
    assert secret.read_text() == "keep\n"


def test_force_refuses_a_directory_where_a_file_goes(origin: Repo, tmp_path: Path) -> None:
    out = tmp_path / "handoff"
    (out / "brief.md").mkdir(parents=True)
    result = initialize(write_spec(tmp_path / "spec"), out, origin.root, force=True)
    assert result.problems == [f"{out / 'brief.md'} is a symlink or not a regular file"]


def test_an_absolute_brief_path_is_refused(origin: Repo, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("private\n")
    out, result = run_init(tmp_path, origin, brief=str(outside))
    assert any("brief" in problem for problem in result.problems)
    assert not out.exists()


def test_a_brief_that_climbs_out_of_the_spec_directory_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    (tmp_path / "outside.md").write_text("private\n")
    out, result = run_init(tmp_path, origin, brief="../outside.md")
    assert any("brief" in problem for problem in result.problems)
    assert not out.exists()


def test_a_brief_symlinked_to_a_file_outside_is_refused(origin: Repo, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("private\n")
    spec = write_spec(tmp_path / "spec", brief="linked.md")
    (tmp_path / "spec" / "linked.md").symlink_to(outside)
    result = initialize(spec, tmp_path / "handoff", origin.root)
    assert result.problems == ["the brief linked.md passes through the symlink linked.md"]
    assert not (tmp_path / "handoff").exists()


def test_a_brief_under_a_symlinked_directory_is_refused(origin: Repo, tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "brief.md").write_text("private\n")
    spec = write_spec(tmp_path / "spec", brief="notes/brief.md")
    (tmp_path / "spec" / "notes").symlink_to(tmp_path / "real")
    result = initialize(spec, tmp_path / "handoff", origin.root)
    assert result.problems == ["the brief notes/brief.md passes through the symlink notes"]


def test_a_brief_named_like_a_credential_is_refused(origin: Repo, tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec", brief="notes/id_rsa")
    (tmp_path / "spec" / "notes").mkdir()
    (tmp_path / "spec" / "notes" / "id_rsa").write_text("key\n")
    result = initialize(spec, tmp_path / "handoff", origin.root)
    assert len(result.problems) == 1
    assert "not a plain document" in result.problems[0]


def test_a_context_symlink_at_head_is_refused(origin: Repo, tmp_path: Path) -> None:
    (origin.root / "link.rs").symlink_to("/etc/hosts")
    origin.commit("add a link")
    _, result = run_init(tmp_path, origin, tasks=[task(context=["link.rs"])])
    assert result.problems == ["task api: context path link.rs does not exist at HEAD"]


def test_a_context_directory_is_refused(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, tasks=[task(context=["src"])])
    assert len(result.problems) == 1


@pytest.mark.parametrize("field", ["tasks", "checks"])
def test_duplicate_ids_are_refused_by_name(origin: Repo, tmp_path: Path, field: str) -> None:
    fields = (
        {"tasks": [task("a"), task("a", writable_paths=["b/**"])]}
        if field == "tasks"
        else {"checks": [CHECK, copy.deepcopy(CHECK)]}
    )
    out, result = run_init(tmp_path, origin, **fields)
    assert any(f"duplicate {field[:-1]} id" in problem for problem in result.problems), (
        result.problems
    )
    assert not out.exists()


def test_an_unknown_dependency_and_an_undefined_check_are_refused_by_name(
    origin: Repo, tmp_path: Path
) -> None:
    _, result = run_init(tmp_path, origin, tasks=[task("a", depends_on=["ghost"])])
    assert "task a depends on the unknown task ghost" in result.problems[0]
    _, result = run_init(tmp_path, origin, tasks=[task("a", checks=["nope"])])
    assert "task a names the undefined check nope" in result.problems[0]


@pytest.mark.parametrize(
    ("remote", "name"),
    [
        ("git@github.com:acme/project.git", "acme/project"),
        ("https://github.com/acme/project", "acme/project"),
        ("git@github-personal:sean-reid/relay.git", "sean-reid/relay"),
        ("ssh://git@github.com/acme/project.git/", "acme/project"),
        ("project", None),
        ("https://gitlab.com/group/sub/project.git", None),
        ("git@gitlab.com:group/sub/project.git", None),
        ("https://github.com/acme/project/extra", None),
        ("/srv/git/acme/project.git", None),
        ("../acme/project", None),
        ("file:///srv/acme/project.git", None),
        ("file://host/acme/project.git", None),
        ("ssh://git@host.example:2222/acme/project.git", "acme/project"),
        ("https://github.com/acme/project/", "acme/project"),
        ("https://github.com/acme/project.git/", "acme/project"),
        ("github-personal:acme/project", "acme/project"),
    ],
)
def test_the_repository_comes_from_the_remote(remote: str, name: str | None) -> None:
    assert repository_name(remote) == name


def test_two_wildcard_segments_and_anything_after_a_double_star_count_as_overlap() -> None:
    assert paths_overlap("a*/x", "*b/x")
    assert paths_overlap("src/**/x.py", "src/y/z.rs")


PINNED_RUN = """\
schema_version: '1.0'
project_id: project
source:
  repository: acme/project
  commit: {commit}
  target_branch: main
brief: brief.md
context: context.json
policy:
  project_profile: personal-standard@1
  autonomy: routine_choices
  publication: on_request
  scope_changes: ask_owner
  theorem_meaning_changes: ask_owner
budget:
  total_usd: '6.80'
  model_usd: '4.80'
  compute_usd: '0.50'
  other_usd: '0.50'
  verification_model_reserve_usd: '0.80'
execution:
  max_parallel_tasks: 1
  deadline_hours: 168
tasks:
- id: a
  kind: code
  environment: shell@project
  goal: Do the a work.
  writable_paths:
  - a/**
  model_budget_usd: '3.00'
  route_policy: standard-code@2
  acceptance_checks:
  - has-reach
- id: b
  kind: documentation
  depends_on:
  - a
  environment: shell@project
  goal: Do the b work.
  writable_paths:
  - b/**
  model_budget_usd: '1.00'
  route_policy: grounded-writing@2
  acceptance_checks:
  - has-reach
acceptance:
  checks_manifest: acceptance.json
  require_all_tasks: true
  require_integrated_candidate_checks: true
  require_complete_audit: true
"""
PINNED_ACCEPTANCE = """\
{
  "schema_version": "1.0",
  "checks": [
    {
      "id": "has-reach",
      "adapter": "command",
      "version": 1,
      "environment": "shell@project",
      "argv": [
        "grep",
        "-q",
        "reach",
        "src/lib.rs"
      ],
      "timeout_seconds": 30
    }
  ]
}
"""
PINNED_CONTEXT = """\
{
  "schema_version": "1.0",
  "tasks": {
    "a": [
      {
        "path": "src/lib.rs",
        "sha256": "452d0a6a637901b96cd95f36922e3e3885a0e04d5e3e066e4743f0be9dd779cc"
      }
    ],
    "b": []
  }
}
"""


def test_a_command_only_spec_keeps_the_bytes_it_always_gave(origin: Repo, tmp_path: Path) -> None:
    tasks = [task("a", context=["src/lib.rs"], tier="standard"), task("b", kind="documentation")]
    tasks[1]["depends_on"] = ["a"]
    out, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    assert sorted(path.name for path in out.iterdir()) == [
        "acceptance.json",
        "attachments",
        "authoring-state.json",
        "brief.md",
        "context.json",
        "decisions.jsonl",
        "run.yaml",
    ]
    commit = origin.git("rev-parse", "HEAD")
    assert (out / "run.yaml").read_text() == PINNED_RUN.format(commit=commit)
    assert (out / "acceptance.json").read_text() == PINNED_ACCEPTANCE
    assert (out / "context.json").read_text() == PINNED_CONTEXT


def test_a_regression_guard_is_written_only_when_the_spec_sets_it(
    origin: Repo, tmp_path: Path
) -> None:
    guard = {
        "id": "still-builds",
        "argv": ["true"],
        "timeout_seconds": 30,
        "regression_guard": True,
    }
    out, result = run_init(
        tmp_path,
        origin,
        tasks=[task(checks=["has-reach", "still-builds"])],
        checks=[CHECK, guard],
    )
    assert result.problems == []
    written = {c["id"]: c for c in json.loads((out / "acceptance.json").read_text())["checks"]}
    assert "regression_guard" not in written["has-reach"]
    assert written["still-builds"]["regression_guard"] is True
    assert prepare(out, origin.root).ready


def test_feedback_shows_output_is_written_only_when_the_spec_sets_it(
    origin: Repo, tmp_path: Path
) -> None:
    hidden = tmp_path / "spec" / "hidden"
    hidden.mkdir(parents=True)
    (hidden / "check.sh").write_text("exit 1\n")
    check = {
        "id": "held",
        "argv": ["sh", "check.sh"],
        "timeout_seconds": 30,
        "held_out": "hidden",
        "feedback_pattern": "case-[0-9]+",
    }
    shown = check | {"id": "shown", "argv": ["sh", "check.sh"], "feedback_shows_output": True}
    out, result = run_init(
        tmp_path, origin, tasks=[task(checks=["held", "shown"])], checks=[dict(check), shown]
    )
    assert result.problems == []
    written = {c["id"]: c for c in json.loads((out / "acceptance.json").read_text())["checks"]}
    assert "feedback_shows_output" not in written["held"]
    assert written["shown"]["feedback_shows_output"] is True
    assert prepare(out, origin.root).ready
    (said,) = [w for w in result.warnings if "feedback_shows_output" in w]
    assert said.startswith("check shown sets feedback_shows_output, which changes nothing")
    assert "never what the check printed" in said


def test_a_task_of_only_regression_guards_is_refused_by_init_and_by_prepare(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, checks=[CHECK | {"regression_guard": True}])
    assert len(result.problems) == 1
    assert "task api has only regression guards" in result.problems[0]
    assert not out.exists()
    ready, _ = run_init(tmp_path / "again", origin)
    path = ready / "acceptance.json"
    data = json.loads(path.read_text())
    data["checks"][0]["regression_guard"] = True
    path.write_text(json.dumps(data))
    refused = prepare(ready, origin.root)
    assert not refused.ready
    assert any("task api has only regression guards" in p for p in refused.problems)


def test_init_help_says_what_the_pull_request_text_is_and_its_limits() -> None:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output)
    text = " ".join(plain.split())
    assert "pull_title and pull_description are optional" in text
    assert "at most 72 characters" in text
    assert "at most 500 characters once its whitespace is collapsed" in text

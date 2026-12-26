import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from test_init import CHECK, manifest_of, run_init, task, write_spec
from test_init import origin as origin
from typer.testing import CliRunner

from relay_cli.init import initialize
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.loading import load_json, load_yaml
from repo_fixture import Repo

HELD_OUT = Path(__file__).parents[3] / "fixtures" / "handoffs" / "held-out"
HIDDEN = {
    "id": "hidden",
    "argv": ["sh", "checks/hidden.sh"],
    "timeout_seconds": 30,
    "held_out": "hidden",
    "feedback_pattern": "case-[0-9]+: expected",
}
SCRIPT = "echo case-1: expected 2\nexit 1\n"


def hold(tmp_path: Path, files: dict[str, str] | None = None) -> None:
    for name, content in (files or {"checks/hidden.sh": SCRIPT}).items():
        target = tmp_path / "spec" / "hidden" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def held_spec(tmp_path: Path, **fields: Any) -> dict[str, Any]:
    hold(tmp_path)
    return {"checks": [CHECK, HIDDEN], "tasks": [task(checks=["has-reach", "hidden"])]} | fields


def acceptance_of(out: Path) -> dict[str, Any]:
    return {
        check["id"]: check for check in load_json((out / "acceptance.json").read_text())["checks"]
    }


def test_a_spec_that_states_the_held_out_fixture_gives_its_manifests(
    origin: Repo, tmp_path: Path
) -> None:
    fixture = load_yaml((HELD_OUT / "run.yaml").read_text())
    checks = load_json((HELD_OUT / "acceptance.json").read_text())["checks"]
    source = HELD_OUT / "heldout" / "iso-tests"
    hold(tmp_path, {"checks/hidden.sh": (source / "checks" / "hidden.sh").read_text()})
    spec = {
        "project_id": fixture["project_id"],
        "target_branch": fixture["source"]["target_branch"],
        "publication": fixture["policy"]["publication"],
        "deadline_hours": fixture["execution"]["deadline_hours"],
        "checks": [
            {k: c[k] for k in ("id", "argv", "timeout_seconds", "feedback_pattern") if k in c}
            | ({"held_out": "hidden"} if "held_out" in c else {})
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
            }
            for t in fixture["tasks"]
        ],
    }
    out, result = run_init(tmp_path, origin, **spec)
    assert result.problems == []

    made = load_yaml((out / "run.yaml").read_text())
    for key in ("project_id", "brief", "context", "policy", "tasks", "acceptance"):
        assert made[key] == fixture[key], key
    head = origin.git("rev-parse", "HEAD")
    assert made["source"] == fixture["source"] | {"repository": "acme/project", "commit": head}
    assert made["budget"] == {
        "total_usd": "3.20",
        "model_usd": "1.20",
        "compute_usd": "0.50",
        "other_usd": "0.50",
        "verification_model_reserve_usd": "0.20",
    }
    assert made["execution"] == {"max_parallel_tasks": 1, "deadline_hours": 24}
    assert fixture["execution"] == made["execution"] | {
        "max_attempt_hours": 1,
        "max_infrastructure_retries": 1,
        "max_semantic_attempts_per_task": 2,
    }
    expected = json.loads((HELD_OUT / "acceptance.json").read_text())
    for check in expected["checks"]:
        if "held_out" in check:
            check["held_out"] = "heldout/api-held-out"
    assert AcceptanceManifest.model_validate(
        load_json((out / "acceptance.json").read_text())
    ) == AcceptanceManifest.model_validate(expected)
    assert (out / "heldout/api-held-out/checks/hidden.sh").read_bytes() == (
        source / "checks" / "hidden.sh"
    ).read_bytes()
    assert prepare(out, origin.root).ready


def test_a_held_out_handoff_goes_through_prepare_and_lists_the_files(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, **held_spec(tmp_path))
    assert result.problems == []
    assert result.written
    assert sorted(path.name for path in out.iterdir()) == [
        "acceptance.json",
        "attachments",
        "authoring-state.json",
        "brief.md",
        "context.json",
        "decisions.jsonl",
        "heldout",
        "run.yaml",
    ]
    assert (out / "heldout/hidden/checks/hidden.sh").read_text() == SCRIPT
    check = acceptance_of(out)["hidden"]
    assert check["held_out"] == "heldout/hidden"
    assert check["feedback_pattern"] == "case-[0-9]+: expected"
    assert manifest_of(out).execution.max_parallel_tasks == 1
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.ready
    assert prepared.index is not None
    assert "heldout/hidden/checks/hidden.sh" in [entry.path for entry in prepared.index.files]


def test_the_same_held_out_spec_twice_gives_identical_bytes(origin: Repo, tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec", **held_spec(tmp_path))
    hold(tmp_path, {"checks/hidden.sh": SCRIPT, "checks/more.sh": "exit 0\n", "a.txt": "a\n"})
    first, second = tmp_path / "one", tmp_path / "two"
    assert initialize(spec, first, origin.root).problems == []
    assert initialize(spec, second, origin.root).problems == []
    names = sorted(path.relative_to(first) for path in first.rglob("*") if path.is_file())
    assert names == sorted(path.relative_to(second) for path in second.rglob("*") if path.is_file())
    assert len(names) == 10
    for name in names:
        if name.name != "authoring-state.json":
            assert (first / name).read_bytes() == (second / name).read_bytes()


def test_os_noise_in_the_held_out_directory_is_left_out(origin: Repo, tmp_path: Path) -> None:
    spec = held_spec(tmp_path)
    (tmp_path / "spec" / "hidden" / ".DS_Store").write_bytes(b"\0")
    out, result = run_init(tmp_path, origin, **spec)
    assert result.problems == []
    assert not (out / "heldout/hidden/.DS_Store").exists()


def test_held_out_files_outside_the_spec_directory_are_refused(
    origin: Repo, tmp_path: Path
) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x.sh").write_text("exit 0\n")
    for name in ("../elsewhere", str(tmp_path / "elsewhere")):
        fields = held_spec(tmp_path, checks=[CHECK, HIDDEN | {"held_out": name}])
        out, result = run_init(tmp_path, origin, **fields)
        assert any("held_out" in p or "held-out directory" in p for p in result.problems), (
            result.problems
        )
        assert not out.exists()


def test_a_held_out_directory_behind_a_symlink_is_refused(origin: Repo, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x.sh").write_text("exit 0\n")
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec" / "hidden").symlink_to(tmp_path / "elsewhere")
    fields = {"checks": [CHECK, HIDDEN], "tasks": [task(checks=["has-reach", "hidden"])]}
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == [
        "check hidden: the held-out directory hidden passes through the symlink hidden"
    ]
    assert not out.exists()


def test_a_symlink_inside_the_held_out_directory_is_refused(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path)
    (tmp_path / "outside.txt").write_text("private\n")
    (tmp_path / "spec" / "hidden" / "link.txt").symlink_to(tmp_path / "outside.txt")
    (tmp_path / "spec" / "hidden" / "linked").symlink_to(tmp_path)
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == [
        "check hidden: the held-out directory hidden holds link.txt, a symlink",
        "check hidden: the held-out directory hidden holds linked, a symlink",
    ]
    assert not out.exists()


def test_a_credential_named_file_is_never_held_out(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path)
    (tmp_path / "spec" / "hidden" / "id_rsa").write_text("key\n")
    out, result = run_init(tmp_path, origin, **fields)
    assert len(result.problems) == 1
    assert "id_rsa, which is not a plain name to hold out" in result.problems[0]
    assert not out.exists()


def test_an_empty_held_out_directory_is_refused(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path)
    (tmp_path / "spec" / "hidden" / "checks" / "hidden.sh").unlink()
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == ["check hidden: the held-out directory hidden holds no files"]
    assert not out.exists()


def test_a_held_out_file_that_lands_on_a_tracked_file_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    fields = held_spec(tmp_path)
    hold(tmp_path, {"src/lib.rs": "pub fn reach() {}\n"})
    (tmp_path / "spec" / "hidden" / "checks" / "hidden.sh").unlink()
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == [
        "check hidden lands a file at src/lib.rs, which is in the source commit"
    ]
    assert not out.exists()


def test_a_task_that_may_write_a_held_out_file_is_refused(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path, tasks=[task(writable_paths=["checks/**"], checks=["hidden"])])
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == [
        "task api may write checks/**, which covers checks/hidden.sh, held out by check hidden"
    ]
    assert not out.exists()


def test_a_held_out_script_must_run_through_an_interpreter(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path, checks=[CHECK, HIDDEN | {"argv": ["checks/hidden.sh"]}])
    _, result = run_init(tmp_path, origin, **fields)
    assert any("must be run through an interpreter" in p for p in result.problems)


def test_a_feedback_pattern_without_held_out_files_is_refused(origin: Repo, tmp_path: Path) -> None:
    spec = {"checks": [CHECK | {"feedback_pattern": "x"}]}
    out, result = run_init(tmp_path, origin, **spec)
    assert any("a feedback pattern needs held-out files" in p for p in result.problems)
    assert not out.exists()


def test_showing_feedback_output_without_a_pattern_is_refused(origin: Repo, tmp_path: Path) -> None:
    spec = {"checks": [CHECK | {"feedback_shows_output": True}]}
    out, result = run_init(tmp_path, origin, **spec)
    assert any("feedback_shows_output needs a feedback pattern" in p for p in result.problems)
    assert not out.exists()


def test_a_refused_held_out_spec_leaves_an_existing_handoff_alone(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, **held_spec(tmp_path))
    assert result.problems == []
    before = {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}
    hold(tmp_path, {"src/lib.rs": "pub fn reach() {}\n"})
    bad = write_spec(tmp_path / "spec", **held_spec(tmp_path))
    refused = initialize(bad, out, origin.root, force=True)
    assert refused.problems
    assert {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".init-")]


def test_force_replaces_the_files_an_earlier_run_wrote(origin: Repo, tmp_path: Path) -> None:
    out, _ = run_init(tmp_path, origin, **held_spec(tmp_path))
    (tmp_path / "spec" / "hidden" / "checks" / "hidden.sh").write_text("echo case-2: expected 3\n")
    result = initialize(tmp_path / "spec" / "spec.yaml", out, origin.root, force=True)
    assert result.problems == []
    assert (out / "heldout/hidden/checks/hidden.sh").read_text() == "echo case-2: expected 3\n"


def test_force_refuses_a_stray_file_in_a_held_out_directory(origin: Repo, tmp_path: Path) -> None:
    out, _ = run_init(tmp_path, origin, **held_spec(tmp_path))
    (out / "heldout/hidden/stale.sh").write_text("exit 0\n")
    result = initialize(tmp_path / "spec" / "spec.yaml", out, origin.root, force=True)
    assert result.problems == [
        f"{out / 'heldout/hidden/stale.sh'} is not written by this spec; "
        "delete it and run init again"
    ]
    assert (out / "heldout/hidden/stale.sh").read_text() == "exit 0\n"


def test_force_refuses_a_held_out_directory_an_earlier_spec_left(
    origin: Repo, tmp_path: Path
) -> None:
    out, _ = run_init(tmp_path, origin, **held_spec(tmp_path))
    renamed = [CHECK, HIDDEN | {"id": "later"}]
    spec = write_spec(
        tmp_path / "spec", **held_spec(tmp_path, checks=renamed, tasks=[task(checks=["later"])])
    )
    result = initialize(spec, out, origin.root, force=True)
    assert result.problems == [
        f"{out / 'heldout/hidden'} is not written by this spec; delete it and run init again"
    ]
    plain = write_spec(tmp_path / "spec")
    assert initialize(plain, out, origin.root, force=True).problems == [
        f"{out / 'heldout/hidden'} is not written by this spec; delete it and run init again"
    ]
    assert (out / "heldout/hidden/checks/hidden.sh").is_file()


def snapshot(out: Path) -> dict[Path, bytes]:
    return {p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "fails",
    ["hidden", "brief.md", "decisions.jsonl", "context.json", "acceptance.json", "run.yaml"],
)
def test_a_move_that_fails_midway_leaves_the_whole_old_handoff(
    origin: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    out, _ = run_init(tmp_path, origin, **held_spec(tmp_path))
    before = snapshot(out)
    (tmp_path / "spec" / "hidden" / "checks" / "hidden.sh").write_text("echo case-2: expected 3\n")
    (tmp_path / "spec" / "brief.md").write_text("# Goal\n\nShip it differently.\n")
    real = os.replace

    def flaky(source: Any, target: Any) -> None:
        if Path(target).name == fails:
            raise OSError("disk gone")
        real(source, target)

    monkeypatch.setattr("relay_cli.init.os.replace", flaky)
    spec = tmp_path / "spec" / "spec.yaml"
    with pytest.raises(OSError, match="disk gone"):
        initialize(spec, out, origin.root, force=True)
    assert snapshot(out) == before
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".init-")]
    monkeypatch.undo()
    assert initialize(spec, out, origin.root, force=True).problems == []
    assert (out / "heldout/hidden/checks/hidden.sh").read_text() == "echo case-2: expected 3\n"


def test_a_first_write_that_fails_leaves_nothing_behind(
    origin: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = write_spec(tmp_path / "spec", **held_spec(tmp_path))
    real = os.replace

    def flaky(source: Any, target: Any) -> None:
        if Path(target).name == "run.yaml":
            raise OSError("disk gone")
        real(source, target)

    monkeypatch.setattr("relay_cli.init.os.replace", flaky)
    with pytest.raises(OSError, match="disk gone"):
        initialize(spec, tmp_path / "handoff", origin.root)
    assert not (tmp_path / "handoff").exists()


@pytest.mark.parametrize("name", [".ssh", ".hidden.sh", ".gitkeep", "id_rsa.d", "secrets.pem"])
def test_hidden_and_credential_like_entries_are_refused_at_any_depth(
    origin: Repo, tmp_path: Path, name: str
) -> None:
    fields = held_spec(tmp_path)
    (tmp_path / "spec" / "hidden" / "checks" / name).mkdir()
    (tmp_path / "spec" / "hidden" / "checks" / name / "inner.txt").write_text("x\n")
    out, result = run_init(tmp_path, origin, **fields)
    assert len(result.problems) == 1
    assert f"holds checks/{name}, " in result.problems[0]
    assert not out.exists()


def test_caches_are_left_out_with_a_warning(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path)
    hold(tmp_path, {"checks/hidden.sh": SCRIPT, "checks/__pycache__/x.pyc": "x", "a.pyc": "y"})
    (tmp_path / "spec" / "hidden" / ".pytest_cache").mkdir()
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == []
    assert sorted(p.name for p in (out / "heldout/hidden").rglob("*") if p.is_file()) == [
        "hidden.sh"
    ]
    (warning,) = [w for w in result.warnings if "left out" in w]
    assert warning.endswith(", which init left out")
    assert all(name in warning for name in ("a.pyc", ".pytest_cache", "checks/__pycache__"))


def test_a_hard_linked_held_out_file_is_refused(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path)
    os.link(tmp_path / "spec" / "hidden" / "checks" / "hidden.sh", tmp_path / "twin.sh")
    out, result = run_init(tmp_path, origin, **fields)
    assert len(result.problems) == 1
    assert "holds checks/hidden.sh, a hard link" in result.problems[0]
    assert not out.exists()


def test_held_out_files_over_the_size_limits_are_refused(
    origin: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fields = held_spec(tmp_path)
    hold(tmp_path, {"checks/hidden.sh": SCRIPT, "big.txt": "x" * 100})
    monkeypatch.setattr("relay_cli.init_files.MAX_FILE_BYTES", 50)
    out, result = run_init(tmp_path, origin, **fields)
    assert len(result.problems) == 1
    assert "holds big.txt, which passes the size limit" in result.problems[0]
    monkeypatch.setattr("relay_cli.init_files.MAX_FILE_BYTES", 1000)
    monkeypatch.setattr("relay_cli.init_files.MAX_TOTAL_BYTES", 100)
    _, result = run_init(tmp_path, origin, **fields)
    assert any("which passes the size limit" in p for p in result.problems)
    assert not out.exists()


def test_a_default_that_blocks_a_task_s_own_writable_path_is_named(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    tasks = [task(writable_paths=["src/**", "tests/unit/**"])]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    assert any(
        "task api may write tests/unit/**, which the default protected path tests/** of check "
        "has-reach blocks; give check has-reach protected_paths in the spec, without the paths "
        "the task must write, to let it write them; that list replaces every default" in w
        for w in result.warnings
    ), result.warnings
    said = [w for w in result.warnings if w.startswith("task api may write src/**")]
    assert len(said) == 1
    assert "can create a path the default protected paths **/conftest.py" in said[0]
    assert "blocks" not in said[0]


def test_a_task_that_can_create_a_nested_conftest_is_warned_before_it_is_paid_for(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    tasks = [task(writable_paths=["src/**", "docs/*.md"])]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    said = [w for w in result.warnings if w.startswith("task api may write ")]
    assert len(said) == 1
    assert said[0].startswith(
        "task api may write src/**, which can create a path the default protected paths "
        "**/conftest.py, **/pytest.ini, **/.pytest.ini, **/pytest.toml, **/.pytest.toml, "
        "**/test_*.py, **/*_test.py of check "
        "has-reach cover, and an attempt that does is refused; give check has-reach "
        "protected_paths in the spec, without the paths the task must write, to let it write them"
    )


def test_a_task_is_warned_about_the_defaults_of_a_check_that_belongs_to_another_task(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    checks = [
        CHECK | {"protected_paths": ["pyproject.toml"]},
        CHECK | {"id": "other", "argv": ["grep", "-q", "reach", "src/lib.rs"]},
    ]
    tasks = [task(), task("web", checks=["other"])]
    tasks[1]["writable_paths"] = ["web/**"]
    _, result = run_init(tmp_path, origin, checks=checks, tasks=tasks)
    assert result.problems == []
    said = [w for w in result.warnings if w.startswith("task api may write ")]
    assert len(said) == 1
    assert said[0].startswith(
        "task api may write api/**, which can create a path the default protected paths "
        "**/conftest.py, **/pytest.ini, **/.pytest.ini, **/pytest.toml, **/.pytest.toml, "
        "**/test_*.py, **/*_test.py of check "
        "other cover, and an attempt that does is refused; give check other protected_paths"
    )
    assert len([w for w in result.warnings if w.startswith("task web may write ")]) == 1


def test_one_warning_per_task_names_the_referenced_checks_and_not_an_unused_one(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    argv = ["grep", "-q", "reach", "src/lib.rs"]
    checks = [
        CHECK | {"argv": list(argv)},
        CHECK | {"id": "second", "argv": list(argv)},
        CHECK | {"id": "idle", "argv": list(argv)},
    ]
    tasks = [task(), task("web", checks=["second"])]
    tasks[1]["writable_paths"] = ["web/**"]
    _, result = run_init(tmp_path, origin, checks=checks, tasks=tasks)
    assert result.problems == []
    said = [w for w in result.warnings if w.startswith("task ") and " may write " in w]
    assert len(said) == 2
    assert all(" of checks has-reach, second cover" in w for w in said)
    assert not any("idle" in w and "may write" in w for w in result.warnings)


def test_a_task_that_runs_two_checks_gets_one_warning_naming_both(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    checks = [
        CHECK | {"argv": ["grep", "-q", "reach", "src/lib.rs"]},
        CHECK | {"id": "second", "argv": ["grep", "-q", "reach", "src/lib.rs"]},
    ]
    tasks = [task(checks=["has-reach", "second"])]
    _, result = run_init(tmp_path, origin, checks=checks, tasks=tasks)
    said = [w for w in result.warnings if w.startswith("task api may write ")]
    assert len(said) == 1
    assert " of checks has-reach, second cover" in said[0]
    assert "give checks has-reach, second protected_paths in the spec" in said[0]


def test_a_task_with_no_way_to_create_a_protected_path_is_not_warned(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    tasks = [task(writable_paths=["src/app.py", "docs/*.md"])]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    assert not any(w.startswith("task api may write ") for w in result.warnings)


def test_an_invalid_feedback_pattern_is_refused_by_check(origin: Repo, tmp_path: Path) -> None:
    fields = held_spec(tmp_path, checks=[CHECK, HIDDEN | {"feedback_pattern": "(unclosed"}])
    out, result = run_init(tmp_path, origin, **fields)
    assert any("check hidden: the feedback pattern does not compile" in p for p in result.problems)
    assert not out.exists()


def test_a_symlinked_held_out_target_is_refused(origin: Repo, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = tmp_path / "handoff"
    out.mkdir()
    (out / "heldout").symlink_to(elsewhere)
    spec = write_spec(tmp_path / "spec", **held_spec(tmp_path))
    result = initialize(spec, out, origin.root, force=True)
    assert result.problems == [f"{out / 'heldout'} is a symlink or not a directory"]
    assert list(elsewhere.iterdir()) == []


def python_repo(origin: Repo, *names: str) -> Repo:
    for name in names:
        origin.write(name, "x = 1\n")
    origin.commit("add python files")
    return origin


PYTEST_DEFAULTS = [
    "**/conftest.py",
    "**/pytest.ini",
    "**/.pytest.ini",
    "**/pytest.toml",
    "**/.pytest.toml",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
    "**/test_*.py",
    "**/*_test.py",
    "uv.lock",
    "requirements.txt",
]
ALL_PYTHON = (
    "pyproject.toml",
    "tests/test_a.py",
    "conftest.py",
    "pkg/conftest.py",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
)


def test_a_command_check_in_a_python_project_protects_the_test_and_config_files(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, *ALL_PYTHON)
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    protected = ["tests/**", *PYTEST_DEFAULTS]
    assert acceptance_of(out)["has-reach"]["protected_paths"] == protected
    assert result.warnings[0] == (
        f"check has-reach gave no protected_paths, so init used {', '.join(protected)}"
    )
    assert [w for w in result.warnings if w.startswith("task api may write api/**")]
    assert len(result.warnings) == 2
    assert prepare(out, origin.root).ready


def test_the_config_defaults_are_named_whether_or_not_the_commit_has_the_files(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml")
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert acceptance_of(out)["has-reach"]["protected_paths"] == PYTEST_DEFAULTS


def test_the_tests_directory_is_a_default_only_when_the_commit_has_it(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    out, _ = run_init(tmp_path, origin)
    assert acceptance_of(out)["has-reach"]["protected_paths"] == ["tests/**", *PYTEST_DEFAULTS]


@pytest.mark.parametrize("name", ["pytest.toml", ".pytest.toml", ".pytest.ini"])
def test_the_newer_pytest_config_names_mark_a_python_project(
    origin: Repo, tmp_path: Path, name: str
) -> None:
    python_repo(origin, name)
    out, _ = run_init(tmp_path, origin)
    assert acceptance_of(out)["has-reach"]["protected_paths"] == PYTEST_DEFAULTS


@pytest.mark.parametrize("name", ["conftest.py", "pytest.ini", "pkg/conftest.py", "pytest.toml"])
def test_a_task_whose_only_writable_path_is_a_default_is_refused_with_the_way_out(
    origin: Repo, tmp_path: Path, name: str
) -> None:
    python_repo(origin, "pyproject.toml")
    out, result = run_init(tmp_path, origin, tasks=[task(writable_paths=[name])])
    assert result.problems == [
        f"task api may write only {name}, which the default protected paths of check has-reach "
        "cover, so every attempt would be refused; give check has-reach protected_paths in the "
        "spec, without the paths the task must write, to let it write them; that list replaces "
        "every default"
    ]
    assert not out.exists()


def test_a_task_with_other_writable_paths_is_warned_and_the_spec_can_change_it(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml")
    tasks = [task(writable_paths=["conftest.py", "src/**"])]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    assert any(
        "task api may write conftest.py, which the default protected path **/conftest.py of "
        "check has-reach blocks; give check has-reach protected_paths in the spec" in warning
        for warning in result.warnings
    )
    spec_checks = [CHECK | {"protected_paths": ["pyproject.toml"]}]
    _, result = run_init(
        tmp_path / "again", origin, checks=spec_checks, tasks=[task(writable_paths=["conftest.py"])]
    )
    assert result.problems == []
    assert not any("may write conftest.py" in warning for warning in result.warnings)


def test_a_new_subpackage_may_have_its_own_config_but_an_existing_one_is_protected(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "libs/old/pyproject.toml", "libs/old/tox.ini")
    out, result = run_init(tmp_path, origin, tasks=[task(writable_paths=["libs/new/**"])])
    assert result.problems == []
    protected = acceptance_of(out)["has-reach"]["protected_paths"]
    assert "libs/old/pyproject.toml" in protected
    assert "libs/old/tox.ini" in protected
    assert "libs/old/setup.cfg" not in protected
    assert not any("libs/new/pyproject.toml" in warning for warning in result.warnings)
    assert not any("libs/new/tox.ini" in warning for warning in result.warnings)


def test_a_python_file_alone_starts_the_defaults(origin: Repo, tmp_path: Path) -> None:
    python_repo(origin, "pkg/a.py")
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert acceptance_of(out)["has-reach"]["protected_paths"] == PYTEST_DEFAULTS


def test_a_project_that_is_not_python_gets_no_defaults_for_a_plain_command(
    origin: Repo, tmp_path: Path
) -> None:
    origin.write("tests/spec.rs", "fn main() {}\n")
    origin.commit("add tests")
    out, result = run_init(tmp_path, origin)
    assert "protected_paths" not in acceptance_of(out)["has-reach"]
    assert not [w for w in result.warnings if "protected_paths" in w]


def test_a_held_out_check_gets_the_defaults_in_a_project_that_is_not_python(
    origin: Repo, tmp_path: Path
) -> None:
    origin.write("tests/spec.rs", "fn main() {}\n")
    origin.commit("add tests")
    out, result = run_init(tmp_path, origin, **held_spec(tmp_path))
    assert result.problems == []
    assert acceptance_of(out)["hidden"]["protected_paths"] == ["tests/**"]
    assert "protected_paths" not in acceptance_of(out)["has-reach"]


def test_the_spec_overrides_the_default_protected_paths(origin: Repo, tmp_path: Path) -> None:
    python_repo(origin, *ALL_PYTHON)
    checks = [CHECK | {"protected_paths": ["pyproject.toml", "lib/**"]}]
    out, result = run_init(tmp_path, origin, checks=checks)
    assert result.problems == []
    assert acceptance_of(out)["has-reach"]["protected_paths"] == ["pyproject.toml", "lib/**"]
    assert result.warnings == []


def test_the_spec_can_empty_the_default_protected_paths(origin: Repo, tmp_path: Path) -> None:
    python_repo(origin, *ALL_PYTHON)
    out, result = run_init(tmp_path, origin, checks=[CHECK | {"protected_paths": []}])
    assert result.problems == []
    assert "protected_paths" not in acceptance_of(out)["has-reach"]
    assert any("protects no paths" in warning for warning in result.warnings)


def test_the_help_text_names_when_the_defaults_apply_and_which_paths_they_are() -> None:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output)
    text = " ".join(plain.split())
    for wanted in (
        "any .py file",
        "tests/** when the commit has a tests directory",
        "conftest.py, pytest.ini, .pytest.ini, pytest.toml and .pytest.toml at any depth",
        "pyproject.toml, tox.ini and setup.cfg at the root and in each directory that has one",
        "in each directory a pytest argv names and each directory above it",
        "test_*.py and *_test.py files under it",
        "a writable path that could create one",
        "refuses a task whose every writable path is covered",
    ):
        assert wanted in text


@pytest.mark.parametrize("held", [True, False])
def test_defaults_never_widen_what_a_task_may_not_write(
    origin: Repo, tmp_path: Path, held: bool
) -> None:
    python_repo(origin, "pyproject.toml", "tests/test_a.py")
    fields = held_spec(tmp_path) if held else {}
    fields["tasks"] = [
        task(writable_paths=["tests/**"], checks=["hidden" if held else "has-reach"])
    ]
    out, result = run_init(tmp_path, origin, **fields)
    check_id = "hidden" if held else "has-reach"
    assert result.problems == [
        "task api may write only tests/**, which the default protected paths of check "
        f"{check_id} cover, so every attempt would be refused; give check {check_id} "
        "protected_paths in the spec, without the paths the task must write, to let it write them; "
        "that list replaces every default"
    ]
    assert not out.exists()


def test_a_task_id_equal_to_a_held_out_check_id_is_refused(origin: Repo, tmp_path: Path) -> None:
    from test_init_lean import PROOF, STATEMENT

    origin.write(PROOF, STATEMENT)
    origin.commit("add the statement")
    proof = {"id": "hidden", "kind": "lean_proof", "proof_file": PROOF, "theorem": "even_add_even"}
    fields = held_spec(tmp_path, tasks=[task(checks=["hidden"]), proof])
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == ["heldout/hidden would hold two sets of files"]
    assert not out.exists()


@pytest.mark.parametrize("name", ["app/[id]/setup.cfg", "we?rd/tox.ini", "a{b}/pyproject.toml"])
def test_a_committed_config_path_that_cannot_be_a_pattern_is_left_out_and_named(
    origin: Repo, tmp_path: Path, name: str
) -> None:
    python_repo(origin, "pyproject.toml", name)
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert name not in acceptance_of(out)["has-reach"]["protected_paths"]
    assert (
        f"check has-reach: {name} is left out of the default protected paths because its name "
        "cannot stand as a pattern; list it in protected_paths to protect it"
    ) in result.warnings
    assert prepare(out, origin.root).ready


def test_nested_config_files_in_vendored_directories_are_covered_by_one_pattern_each(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(
        origin,
        "pyproject.toml",
        "vendor/a/setup.cfg",
        "vendor/b/tox.ini",
        "web/node_modules/c/pyproject.toml",
        "libs/old/tox.ini",
    )
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    protected = acceptance_of(out)["has-reach"]["protected_paths"]
    assert protected == [
        *PYTEST_DEFAULTS[:5],
        "pyproject.toml",
        "tox.ini",
        "libs/old/tox.ini",
        "setup.cfg",
        "**/test_*.py",
        "**/*_test.py",
        "uv.lock",
        "requirements.txt",
        "**/vendor/**",
        "**/node_modules/**",
    ]
    assert [w for w in result.warnings if "left out" in w] == []


def test_a_go_repo_with_one_script_and_a_task_without_a_language_gets_the_python_defaults(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "go.mod", "main.go", "scripts/gen.py")
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert acceptance_of(out)["has-reach"]["protected_paths"] == PYTEST_DEFAULTS
    assert result.warnings[0] == (
        f"check has-reach gave no protected_paths, so init used {', '.join(PYTEST_DEFAULTS)}"
    )
    assert len(result.warnings) == 2


def test_an_expected_failure_that_does_not_compile_is_refused(origin: Repo, tmp_path: Path) -> None:
    fields = {"checks": [CHECK | {"expected_failure": "(unclosed"}]}
    out, result = run_init(tmp_path, origin, **fields)
    assert any("check has-reach: expected_failure does not compile" in p for p in result.problems)
    assert not out.exists()


def test_an_expected_failure_reaches_the_manifest(origin: Repo, tmp_path: Path) -> None:
    fields = {"checks": [CHECK | {"expected_failure": "KeyError: sink"}]}
    out, result = run_init(tmp_path, origin, **fields)
    assert not result.problems
    assert acceptance_of(out)["has-reach"]["expected_failure"] == "KeyError: sink"


def test_an_expected_failure_on_a_regression_guard_is_refused(origin: Repo, tmp_path: Path) -> None:
    fields = {
        "checks": [
            dict(CHECK),
            CHECK
            | {"id": "guard", "argv": ["true"], "regression_guard": True, "expected_failure": "x"},
        ]
    }
    out, result = run_init(tmp_path, origin, **fields)
    assert any("check guard: a regression guard passes now" in p for p in result.problems)
    assert not out.exists()


def test_a_refactor_and_its_replay_settings_reach_the_manifests(
    origin: Repo, tmp_path: Path
) -> None:
    guard = CHECK | {
        "regression_guard": True,
        "normalize": [r"\d\d:\d\d"],
        "known_diffs": ["^pid: "],
    }
    out, result = run_init(
        tmp_path, origin, checks=[guard], tasks=[task(checks=["has-reach"], refactor=True)]
    )
    assert not result.problems
    manifest = manifest_of(out)
    assert manifest.schema_version == "1.1"
    assert manifest.tasks[0].refactor is True
    found = load_json((out / "acceptance.json").read_text())
    assert found["schema_version"] == "1.1"
    assert found["checks"][0]["normalize"] == [r"\d\d:\d\d"]
    assert found["checks"][0]["known_diffs"] == ["^pid: "]
    assert prepare(out, origin.root).ready


def test_a_handoff_without_either_keeps_the_first_schema_versions(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin)
    assert not result.problems
    assert manifest_of(out).schema_version == "1.0"
    assert load_json((out / "acceptance.json").read_text())["schema_version"] == "1.0"


def test_a_replay_pattern_that_does_not_compile_is_refused(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, checks=[CHECK | {"normalize": ["(unclosed"]}])
    assert any(
        "check has-reach: a normalize pattern does not compile" in p for p in result.problems
    )
    assert not out.exists()


def test_a_refactor_must_be_a_code_task(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(kind="documentation", refactor=True)])
    assert result.problems
    assert not out.exists()


def pytest_check(*args: str) -> dict[str, Any]:
    return CHECK | {"argv": ["python", "-m", "pytest", "-q", *args]}


def protected_by(origin: Repo, tmp_path: Path, *args: str, tasks: Any = None) -> list[str]:
    fields: dict[str, Any] = {"checks": [pytest_check(*args)]}
    if tasks:
        fields["tasks"] = tasks
    out, result = run_init(tmp_path, origin, **fields)
    assert result.problems == []
    return list(acceptance_of(out)["has-reach"]["protected_paths"])


def test_a_new_subpackage_may_have_its_own_config_but_a_named_directory_and_its_parents_may_not(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/a.py", "libs/other/a.py")
    protected = protected_by(origin, tmp_path, "src/suite")
    for name in ("pyproject.toml", "tox.ini", "setup.cfg"):
        assert name in protected
        assert f"src/suite/{name}" in protected
        assert f"src/{name}" in protected
        assert f"libs/new/{name}" not in protected
        assert f"libs/other/{name}" not in protected
    assert not any(p.startswith("**/pyproject") for p in protected)


def test_a_named_test_file_protects_the_config_of_its_directory_and_above(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    protected = protected_by(origin, tmp_path, "src/suite/test_s.py::test_s", "-k", "s")
    assert "src/suite/tox.ini" in protected
    assert "src/setup.cfg" in protected
    assert not any(p.endswith("**/test_*.py") for p in protected)


def test_a_check_with_no_path_collects_from_the_root_and_protects_test_files_everywhere(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    protected = protected_by(origin, tmp_path)
    assert "**/test_*.py" in protected
    assert "**/*_test.py" in protected
    assert "src/suite/__init__.py" in protected
    assert not any(p.endswith("/tox.ini") for p in protected)


def test_test_files_are_protected_only_under_a_directory_the_check_names(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py", "src/other/test_o.py")
    protected = protected_by(origin, tmp_path, "src/suite")
    assert "src/suite/**/test_*.py" in protected
    assert "src/suite/**/*_test.py" in protected
    assert "src/suite/__init__.py" in protected
    assert "src/other/__init__.py" not in protected
    assert not any(p.startswith("src/other") for p in protected)


def test_a_check_that_names_one_file_leaves_new_test_files_elsewhere_unprotected(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    protected = protected_by(origin, tmp_path, "src/suite/test_s.py")
    assert not any("test_*.py" in p or "_test.py" in p for p in protected)
    assert "src/suite/__init__.py" in protected


def test_a_task_that_may_write_the_named_directory_is_warned_of_the_config_it_could_add(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    fields = {"checks": [pytest_check("src/suite")], "tasks": [task(writable_paths=["src/**"])]}
    _, result = run_init(tmp_path, origin, **fields)
    said = [w for w in result.warnings if w.startswith("task api may write src/**")]
    assert len(said) == 1
    assert "src/suite/tox.ini" in said[0]
    assert "src/suite/__init__.py" in said[0]
    assert "src/suite/**/test_*.py" in said[0]


def test_a_task_that_writes_elsewhere_is_not_warned_about_a_named_directory(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    fields = {
        "checks": [pytest_check("src/suite")],
        "tasks": [task(writable_paths=["libs/new/**"])],
    }
    _, result = run_init(tmp_path, origin, **fields)
    said = [w for w in result.warnings if w.startswith("task api may write")]
    assert len(said) == 1
    assert "src/suite" not in said[0]
    assert "pyproject.toml" not in said[0]


def test_a_tests_only_task_checked_by_a_tool_that_runs_no_pytest_is_warned_and_not_refused(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    checks = [CHECK | {"argv": ["ruff", "check", "."]}]
    tasks = [task(writable_paths=["src/suite/test_new.py"])]
    out, result = run_init(tmp_path, origin, checks=checks, tasks=tasks)
    assert result.problems == []
    assert "**/test_*.py" in acceptance_of(out)["has-reach"]["protected_paths"]
    assert any("src/suite/test_new.py" in w and "blocks" in w for w in result.warnings), (
        result.warnings
    )


def test_a_tests_only_task_checked_by_a_parsed_pytest_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    tasks = [task(writable_paths=["src/suite/test_new.py"])]
    _, result = run_init(tmp_path, origin, checks=[pytest_check("src/suite")], tasks=tasks)
    assert len(result.problems) == 1
    assert "every attempt would be refused" in result.problems[0]


def test_an_argv_init_cannot_read_leaves_nested_config_to_the_controller_but_covers_conftest(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    check = CHECK | {"argv": ["sh", "-c", "cd src && python -m pytest -q"]}
    out, result = run_init(tmp_path, origin, checks=[check], tasks=[task(writable_paths=["x/**"])])
    protected = acceptance_of(out)["has-reach"]["protected_paths"]
    assert "**/conftest.py" in protected
    assert not {"**/pyproject.toml", "**/tox.ini", "**/setup.cfg"} & set(protected)
    assert result.problems == []
    tasks = [task(writable_paths=["libs/new/conftest.py"])]
    _, result = run_init(tmp_path / "b", origin, checks=[check], tasks=tasks)
    assert len(result.problems) == 1
    opaque = CHECK | {"argv": ["xargs", "sh", "-c", "pytest src/suite $0"]}
    out, result = run_init(
        tmp_path / "c", origin, checks=[opaque], tasks=[task(writable_paths=["x/**"])]
    )
    assert {"**/pyproject.toml", "**/tox.ini", "**/setup.cfg"} <= set(
        acceptance_of(out)["has-reach"]["protected_paths"]
    )


@pytest.mark.parametrize("name", ["PYTHONPATH", "PYTEST_ADDOPTS"])
def test_a_pytest_check_that_sets_a_variable_the_plugin_needs_is_refused(
    origin: Repo, tmp_path: Path, name: str
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    check = CHECK | {"argv": ["sh", "-c", f"{name}=src pytest src/suite"]}
    _, result = run_init(tmp_path, origin, checks=[check], tasks=[task(writable_paths=["x/**"])])
    assert any(
        f"sets {name}" in problem and "could never pass" in problem for problem in result.problems
    )


def test_a_doctest_run_warns_a_task_that_may_write_a_module_it_imports(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/a.py")
    check = pytest_check("--doctest-modules", "src/suite")
    tasks = [task(writable_paths=["src/suite/**", "docs/*.md"])]
    _, result = run_init(tmp_path, origin, checks=[check], tasks=tasks)
    said = [w for w in result.warnings if "runs pytest with doctests" in w]
    assert len(said) == 1
    assert said[0].startswith("task api may write src/suite/**, and check has-reach")
    other = [task(writable_paths=["libs/**"])]
    _, result = run_init(tmp_path / "b", origin, checks=[check], tasks=other)
    assert not [w for w in result.warnings if "runs pytest with doctests" in w]
    _, result = run_init(tmp_path / "c", origin, checks=[pytest_check("src/suite")], tasks=tasks)
    assert not [w for w in result.warnings if "runs pytest with doctests" in w]


def test_a_doctest_run_of_one_module_warns_a_task_that_may_write_it(
    origin: Repo, tmp_path: Path
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/a.py", "src/suite/b.py")
    check = pytest_check("--doctest-modules", "src/suite/a.py::thing")
    for writable, expected in ((["src/suite/a.py"], 1), (["src/suite/b.py"], 0)):
        _, result = run_init(
            tmp_path / writable[0].replace("/", "_"),
            origin,
            checks=[check],
            tasks=[task(writable_paths=writable)],
        )
        said = [w for w in result.warnings if "runs pytest with doctests" in w]
        assert len(said) == expected, writable


def test_a_doctest_glob_run_does_not_warn_about_modules(origin: Repo, tmp_path: Path) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/a.py")
    check = pytest_check("--doctest-glob=*.rst", "src/suite")
    _, result = run_init(
        tmp_path, origin, checks=[check], tasks=[task(writable_paths=["src/suite/**"])]
    )
    assert not [w for w in result.warnings if "runs pytest with doctests" in w]


@pytest.mark.parametrize(
    "script",
    [
        "PYTHONPATH=src pytest src/suite",
        "env -i pytest src/suite",
        "export PYTEST_ADDOPTS=-q; pytest",
    ],
)
def test_the_refusal_covers_a_check_that_lists_its_own_protected_paths(
    origin: Repo, tmp_path: Path, script: str
) -> None:
    python_repo(origin, "pyproject.toml", "src/suite/test_s.py")
    check = CHECK | {"argv": ["sh", "-c", script], "protected_paths": ["tests/**"]}
    _, result = run_init(tmp_path, origin, checks=[check], tasks=[task(writable_paths=["x/**"])])
    assert any("could never pass" in problem for problem in result.problems)

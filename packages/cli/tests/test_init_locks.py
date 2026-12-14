"""Lock files in a handoff: protected by default, opened by `dependencies: change`, and the
warnings init gives for what the install refuses."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_init import CHECK, manifest_of, run_init, task
from test_init import origin as origin
from typer.testing import CliRunner

from relay_cli.init_files import (
    LOCK_PATTERNS,
    default_protected,
    go_protected,
    rust_protected,
    tofu_protected,
    typescript_protected,
)
from relay_cli.init_spec import read_spec
from relay_cli.main import app
from relay_cli.source import write_bundle
from relay_controller import deps_go, deps_node, deps_python, deps_rust, deps_tofu
from relay_controller.verify import scope_problems
from relay_controller.workspace import Workspace
from relay_domain import dependency_files
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.identifiers import glob_covers
from relay_domain.loading import load_json
from relay_store.gitio import git
from repo_fixture import Repo

UV_LOCK = """version = 1
requires-python = ">=3.12"

[[package]]
name = "demo"
version = "0.1.0"
source = { editable = "." }
dependencies = [{ name = "fine" }, { name = "legacy" }, { name = "forked" }]

[[package]]
name = "fine"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/aa/fine-1.0.0-py3-none-any.whl", hash = "sha256:aa", size = 10 },
]

[[package]]
name = "legacy"
version = "2.0.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://files.pythonhosted.org/packages/bb/legacy-2.0.0.tar.gz", hash = "sha256:bb", size = 10 }

[[package]]
name = "forked"
version = "3.0.0"
source = { git = "https://github.com/octo-org/example?rev=0123abc#0123abc" }
"""
PACKAGE_LOCK = {
    "name": "demo",
    "lockfileVersion": 3,
    "packages": {
        "": {"name": "demo", "version": "1.0.0"},
        "node_modules/fine": {
            "version": "1.0.0",
            "resolved": "https://registry.npmjs.org/fine/-/fine-1.0.0.tgz",
            "integrity": "sha512-aa",
        },
        "node_modules/forked": {
            "version": "1.0.0",
            "resolved": "git+ssh://git@github.com/octo-org/example.git#0123abc",
        },
    },
}
GO_MOD = """module example.test/demo

go 1.27

require (
	github.com/octo-org/fine v1.0.0
	corp/octo-org/example v2.0.0 // indirect
)

replace github.com/octo-org/fine => ../fine
"""
CARGO_LOCK = """version = 3

[[package]]
name = "demo"
version = "0.1.0"
dependencies = ["fine", "forked"]

[[package]]
name = "fine"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "0000000000000000000000000000000000000000000000000000000000000000"

[[package]]
name = "forked"
version = "0.2.0"
source = "git+https://github.com/octo-org/example?rev=0123abc#0123abc"
"""


HASH = "--hash=sha256:" + "0" * 64
REQUIREMENTS = f"fine==1.0.0 {HASH}\nforked @ git+https://example.test/x\n"


def python_project(repo: Repo, *names: str) -> None:
    repo.write("pyproject.toml", '[project]\nname = "demo"\nversion = "0.1.0"\n')
    repo.write("demo/__init__.py", "")
    for name in names:
        repo.write(name, {"uv.lock": UV_LOCK}.get(name, REQUIREMENTS))
    repo.commit("a python project")


def covers(patterns: list[str], path: str) -> bool:
    return any(glob_covers(pattern, path) for pattern in patterns)


def protected_in(out: Path) -> list[str]:
    checks = load_json((out / "acceptance.json").read_text())["checks"]
    found: list[str] = checks[0]["protected_paths"]
    return found


def test_a_python_project_protects_its_lock_files_and_the_task_cannot_write_them(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    out, result = run_init(tmp_path, origin, tasks=[task("demo", writable_paths=["**"])])
    assert result.problems == []
    assert covers(protected_in(out), "uv.lock")
    assert covers(protected_in(out), "requirements.txt")
    commit = manifest_of(out).source.commit
    origin.git("update-ref", f"refs/relay/checkpoints/{commit}", commit)
    bundle = tmp_path / "source.bundle"
    write_bundle(origin.root, commit, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, commit)
    tree = workspace.checkout(commit, "attempt")
    (tree / "uv.lock").write_text(UV_LOCK + "\n")
    (tree / "demo" / "new.py").write_text("x = 1\n")
    changed = workspace.commit_all(tree, "edit the lock")
    acceptance = AcceptanceManifest.model_validate(load_json((out / "acceptance.json").read_text()))
    task_ = manifest_of(out).tasks[0]
    problems = scope_problems(workspace, task_, commit, changed, acceptance.checks)
    assert problems == ["uv.lock is protected by check has-reach"]
    assert git(tree, "diff", "--name-only", commit, changed).stdout.decode().split() == [
        "demo/new.py",
        "uv.lock",
    ]


def test_a_dependencies_change_task_may_write_the_lock_files_and_init_says_what_that_means(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    spec = [task("demo", writable_paths=["uv.lock"], dependencies="change")]
    out, result = run_init(tmp_path, origin, tasks=spec)
    assert result.problems == []
    assert not covers(protected_in(out), "uv.lock")
    assert not covers(protected_in(out), "requirements.txt")
    assert not covers(protected_in(out), "pyproject.toml")
    assert covers(protected_in(out), "tox.ini")
    assert any(
        w.startswith("task demo changes dependencies")
        and "lock files and the manifests" in w
        and "re-submit from the new commit" in w
        for w in result.warnings
    )


def test_a_check_shared_with_a_task_that_cannot_reach_the_files_is_a_warning(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    tasks = [
        task("one", writable_paths=["uv.lock"], dependencies="change"),
        task("two", writable_paths=["demo/**"]),
    ]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    assert result.problems == []
    assert any(
        "no longer protects the lock files and manifests, and task two uses it too" in w
        for w in result.warnings
    )


def test_a_check_shared_with_a_task_that_can_write_the_files_is_a_problem(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    tasks = [
        task("one", writable_paths=["uv.lock"], dependencies="change"),
        task("two", writable_paths=["**"], depends_on=["one"]),
    ]
    _, result = run_init(tmp_path, origin, tasks=tasks)
    assert any(
        p.startswith("task two may write uv.lock") and "check has-reach" in p
        for p in result.problems
    )


def test_a_changing_task_whose_check_states_protected_paths_over_a_lock_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    check = CHECK | {"protected_paths": ["uv.lock", "tests/**"]}
    spec = [task("demo", writable_paths=["uv.lock"], dependencies="change")]
    _, result = run_init(tmp_path, origin, tasks=spec, checks=[check])
    assert any(
        "task demo changes dependencies and may write uv.lock" in p and "check has-reach" in p
        for p in result.problems
    )


def test_a_changing_task_with_stated_protected_paths_that_leave_the_files_out_is_fine(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    check = CHECK | {"protected_paths": ["tests/**"]}
    spec = [task("demo", writable_paths=["uv.lock"], dependencies="change")]
    _, result = run_init(tmp_path, origin, tasks=spec, checks=[check])
    assert result.problems == []


def test_a_task_with_the_default_lock_protection_and_only_a_lock_to_write_is_refused(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    _, result = run_init(tmp_path, origin, tasks=[task("demo", writable_paths=["uv.lock"])])
    assert any("task demo may write only uv.lock" in p for p in result.problems)


@pytest.mark.parametrize(
    "fields",
    [
        {"dependencies": "update"},
        {"dependencies": True},
        {"dependencies": "change", "kind": "documentation", "goal": "Write it."},
    ],
)
def test_only_the_value_change_is_accepted_on_a_code_task(
    origin: Repo, tmp_path: Path, fields: dict[str, Any]
) -> None:
    python_project(origin, "uv.lock")
    _, result = run_init(tmp_path, origin, tasks=[task("demo", **fields)])
    assert result.problems != []


def test_a_uv_lock_with_a_git_package_and_a_package_with_no_wheel_is_warned_about(
    origin: Repo, tmp_path: Path
) -> None:
    python_project(origin, "uv.lock")
    _, result = run_init(tmp_path, origin)
    assert (
        "task api: uv.lock lists forked from git, which relay does not install" in result.warnings
    )
    assert (
        "task api: uv.lock lists legacy with no wheel, and relay installs wheels only"
        in result.warnings
    )
    assert not any("fine" in w for w in result.warnings)


def test_a_requirements_line_from_git_is_warned_about(origin: Repo, tmp_path: Path) -> None:
    python_project(origin, "requirements.txt")
    _, result = run_init(tmp_path, origin)
    assert (
        "task api: requirements.txt lists forked from git, which relay does not install"
        in result.warnings
    )


def test_a_clean_python_lock_gives_no_install_warning(origin: Repo, tmp_path: Path) -> None:
    origin.write("pyproject.toml", '[project]\nname = "demo"\nversion = "0.1.0"\n')
    origin.write("uv.lock", UV_LOCK.split('[[package]]\nname = "legacy"')[0])
    origin.commit("a clean lock")
    _, result = run_init(tmp_path, origin)
    assert not any("uv.lock lists" in w for w in result.warnings)


def test_an_npm_lock_with_a_git_package_is_warned_about(repo: Repo, tmp_path: Path) -> None:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    repo.write("package.json", '{"name": "demo"}\n')
    repo.write("package-lock.json", json.dumps(PACKAGE_LOCK))
    repo.write("src/index.ts", "export {};\n")
    repo.commit("a node project")
    _, result = run_init(tmp_path, repo, tasks=[task("demo", language="typescript")])
    assert (
        "task demo: package-lock.json lists forked from git, which relay does not install"
        in result.warnings
    )


def test_a_go_mod_with_a_module_the_proxy_does_not_serve_is_warned_about(
    repo: Repo, tmp_path: Path
) -> None:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    repo.write("go.mod", GO_MOD)
    repo.write("go.sum", "")
    repo.write("demo.go", "package demo\n")
    repo.commit("a go module")
    _, result = run_init(tmp_path, repo, tasks=[task("demo", language="go")])
    names = "../fine, corp/octo-org/example"
    assert any(w.startswith(f"task demo: go.mod names {names}") for w in result.warnings)


def test_a_cargo_lock_with_a_git_package_is_warned_about(repo: Repo, tmp_path: Path) -> None:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    repo.write("Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    repo.write("Cargo.lock", CARGO_LOCK)
    repo.write("src/lib.rs", "")
    repo.commit("a crate")
    _, result = run_init(tmp_path, repo, tasks=[task("demo", language="rust")])
    assert any("forked 0.2.0 is a git dependency" in w for w in result.warnings)


def test_a_committed_vendor_directory_is_named_with_its_size(repo: Repo, tmp_path: Path) -> None:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    repo.write("go.mod", "module example.test/demo\n\ngo 1.27\n")
    repo.write("go.sum", "")
    repo.write("demo.go", "package demo\n")
    repo.write("vendor/example.test/big/big.go", "x" * (3 << 20))
    repo.commit("a vendored module")
    _, result = run_init(tmp_path, repo, tasks=[task("demo", language="go")])
    assert (
        "the commit holds vendor/ (3.0 MiB), which task demo installs from as it is instead of "
        "the lock; it adds that much to the repository"
    ) in result.warnings


def test_a_committed_npm_cache_is_named_with_its_size(repo: Repo, tmp_path: Path) -> None:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    repo.write("package.json", '{"name": "demo"}\n')
    repo.write("package-lock.json", "{}\n")
    repo.write(".npm-cache/_cacache/content-v2/aa", "y" * 2048)
    repo.commit("a cached project")
    _, result = run_init(tmp_path, repo, tasks=[task("demo", language="typescript")])
    assert any(w.startswith("the commit holds .npm-cache/ (2 KiB)") for w in result.warnings)


def test_no_directory_warning_without_a_committed_copy(origin: Repo, tmp_path: Path) -> None:
    python_project(origin, "uv.lock")
    _, result = run_init(tmp_path, origin)
    assert not any(w.startswith("the commit holds") for w in result.warnings)


def test_every_lock_an_ecosystem_installs_from_is_protected_by_default() -> None:
    ecosystems = {
        "python": (deps_python.PYTHON, default_protected(frozenset({"a.py"}))),
        "node": (deps_node.NODE, typescript_protected(frozenset())),
        "go": (deps_go.GO, go_protected(frozenset())),
        "rust": (deps_rust.RUST, rust_protected(frozenset())),
        "tofu": (deps_tofu.TOFU, tofu_protected()),
    }
    for name, (ecosystem, patterns) in ecosystems.items():
        locks = [n for n in ecosystem.reads if n in LOCK_PATTERNS or f"**/{n}" in LOCK_PATTERNS]
        assert locks, name
        for lock in locks:
            assert covers(list(patterns), lock), f"{name} does not protect {lock}"


def test_the_help_names_the_field_and_the_lock_defaults() -> None:
    text = " ".join(CliRunner().invoke(app, ["init", "--help"]).output.split())
    assert "dependencies: change" in text
    assert "uv.lock and requirements.txt at the root" in text


def test_the_spec_reads_dependencies_change(tmp_path: Path) -> None:
    (tmp_path / "brief.md").write_text("# Goal\n")
    spec = tmp_path / "spec.yaml"
    spec.write_text(
        "brief: brief.md\n"
        "tasks:\n"
        "  - {id: a, kind: code, goal: g, writable_paths: [uv.lock], checks: [c], dependencies: change}\n"
        "checks:\n"
        f"  - {json.dumps(CHECK | {'id': 'c'})}\n"
    )
    parsed, problems = read_spec(spec)
    assert problems == []
    assert parsed is not None
    assert parsed.tasks[0].dependencies == "change"


def test_only_the_packages_uv_export_installs_are_checked(origin: Repo, tmp_path: Path) -> None:
    lock = UV_LOCK.replace(
        'dependencies = [{ name = "fine" }, { name = "legacy" }, { name = "forked" }]\n',
        'dependencies = [{ name = "fine" }]\n\n[package.optional-dependencies]\nextra = [{ name = "legacy" }]\n\n[package.dev-dependencies]\ndocs = [{ name = "forked" }]\n',
    )
    origin.write("pyproject.toml", '[project]\nname = "demo"\nversion = "0.1.0"\n')
    origin.write("uv.lock", lock)
    origin.commit("extras and a non-default group")
    _, result = run_init(tmp_path, origin)
    assert not any("uv.lock lists" in w for w in result.warnings)


def test_a_default_group_package_is_checked(origin: Repo, tmp_path: Path) -> None:
    lock = UV_LOCK.replace(
        'dependencies = [{ name = "fine" }, { name = "legacy" }, { name = "forked" }]\n',
        'dependencies = [{ name = "fine" }]\n\n[package.dev-dependencies]\ndev = [{ name = "legacy" }]\n',
    )
    origin.write("pyproject.toml", '[project]\nname = "demo"\nversion = "0.1.0"\n')
    origin.write("uv.lock", lock)
    origin.commit("a dev dependency")
    _, result = run_init(tmp_path, origin)
    assert (
        "task api: uv.lock lists legacy with no wheel, and relay installs wheels only"
        in result.warnings
    )


def test_a_requirements_file_without_hashes_or_beside_a_uv_lock_gets_no_warning(
    origin: Repo, tmp_path: Path
) -> None:
    origin.write("pyproject.toml", '[project]\nname = "demo"\nversion = "0.1.0"\n')
    origin.write("requirements.txt", "forked @ git+https://example.test/x\n")
    origin.commit("an unhashed list")
    _, result = run_init(tmp_path, origin)
    assert not any("requirements.txt lists" in w for w in result.warnings)


MALFORMED = [
    b"",
    b"\x00\xff\xfe not text \x80",
    b"[[package",
    b"[1, 2, 3]",
    b'{"packages": [1, 2]}',
    b'{"packages": {"node_modules/x": 5, "": null}}',
    b"[" * 100_000,
    b'{"a":' * 100_000,
    b"package = 1\n",
    b"[[package]]\nname = 3\nsource = 4\n",
    b"module x\n)\n)\nrequire (\nreplace\n",
    b"x" * ((24 << 20) + 1),
]


@pytest.mark.parametrize("raw", MALFORMED)
def test_the_readers_survive_any_bytes(raw: bytes) -> None:
    assert not dependency_files.uv_lock(raw, raw)
    assert not dependency_files.npm_lock(raw)
    assert not dependency_files.requirements(raw)
    assert isinstance(dependency_files.go_module_file(raw), list)


@pytest.mark.parametrize("raw", MALFORMED)
def test_init_does_not_fail_on_a_damaged_lock(origin: Repo, tmp_path: Path, raw: bytes) -> None:
    for name in ("uv.lock", "requirements.txt", "package-lock.json", "go.mod", "pyproject.toml"):
        origin.write(name, raw)
    origin.write("a.py", "x = 1\n")
    origin.commit("damaged files")
    for language in (None, "typescript", "go"):
        fields = {} if language is None else {"language": language}
        run_init(tmp_path / str(language), origin, tasks=[task("demo", **fields)])


def test_a_stray_bracket_in_go_mod_is_ignored() -> None:
    assert dependency_files.go_module_file(b"module x\n)\nrequire example.test/a v1.0.0\n") == []

"""`language: typescript` in a spec: the environment, the default protected paths, the warnings."""

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from node_handoff import SPEC, node_repo, write_spec
from node_support import HELD_OUT
from policy_fixture import on_current_policies
from pydantic import TypeAdapter
from test_init import manifest_of
from typer.testing import CliRunner

from relay_cli.init import initialize
from relay_cli.init_files import TYPESCRIPT_PROJECT_FILES, typescript_protected
from relay_cli.init_spec import read_spec
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.identifiers import RelativeGlob, glob_covers
from relay_domain.loading import load_json, load_yaml
from repo_fixture import Repo

GOLDEN = Path(__file__).parents[3] / "fixtures" / "handoffs" / "typescript-module"
STUB = "export const total = (): number => 0;\n"
PINNED = [*TYPESCRIPT_PROJECT_FILES, "**/*.test.ts", "**/test/**"]


def acceptance_checks(out: Path) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = load_json((out / "acceptance.json").read_text())["checks"]
    return checks


@pytest.fixture
def node(repo: Repo) -> Repo:
    return node_repo(repo, STUB)


def spec_in(tmp_path: Path, change: Any = None) -> Path:
    path = write_spec(tmp_path / "spec")
    if change is not None:
        data = copy.deepcopy(SPEC)
        change(data)
        path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def test_a_typescript_spec_gives_the_golden_manifests_and_prepare_accepts_it(
    node: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path), out, node.root)
    assert made.problems == []
    assert prepare(out, node.root).ready
    wanted = on_current_policies(load_yaml((GOLDEN / "run.yaml").read_text()))
    got = load_yaml((out / "run.yaml").read_text())
    assert got["source"] == wanted["source"] | {"commit": node.git("rev-parse", "HEAD")}
    assert {k: v for k, v in got.items() if k != "source"} == {
        k: v for k, v in wanted.items() if k != "source"
    }
    assert (out / "acceptance.json").read_text() == (GOLDEN / "acceptance.json").read_text()
    held = out / "heldout" / "held" / "test" / "held" / "holdout.test.ts"
    assert held.read_bytes() == (HELD_OUT / "test" / "held" / "holdout.test.ts").read_bytes()


def test_the_defaults_cover_the_package_files_the_cache_the_configs_and_committed_tests(
    node: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path), out, node.root)
    assert {c["id"]: c["protected_paths"] for c in acceptance_checks(out)} == {
        "unit": PINNED,
        "held": PINNED,
    }
    assert any(w.startswith("the commit holds .npm-cache/ (") for w in made.warnings)
    assert [w for w in made.warnings if not w.startswith("the commit holds")] == [
        f"check {name} gave no protected_paths, so init used {', '.join(PINNED)}"
        for name in ("unit", "held")
    ] + ["task toy runs in node@26, and the lock lists esbuild: its install script won't run"]


def test_a_commit_without_tests_still_gets_the_package_files_and_the_configs(
    repo: Repo, tmp_path: Path
) -> None:
    repo.write("package.json", '{"name": "bare"}\n')
    repo.write("package-lock.json", "{}\n")
    repo.write(".npm-cache/_cacache/index-v5/aa", "x\n")
    repo.write("src/index.ts", "export {};\n")
    repo.commit("a project with no tests")

    def only_unit(data: dict[str, Any]) -> None:
        data["checks"].pop()
        data["tasks"][0]["checks"] = ["unit"]

    out = tmp_path / "handoff"
    assert initialize(spec_in(tmp_path, only_unit), out, repo.root).problems == []
    (check,) = acceptance_checks(out)
    assert check["protected_paths"] == list(TYPESCRIPT_PROJECT_FILES)


def test_stated_protected_paths_replace_the_defaults(node: Repo, tmp_path: Path) -> None:
    def state(data: dict[str, Any]) -> None:
        data["checks"][0]["protected_paths"] = ["package.json"]

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, state), out, node.root)
    assert made.problems == []
    checks = {c["id"]: c for c in acceptance_checks(out)}
    assert checks["unit"]["protected_paths"] == ["package.json"]
    assert checks["held"]["protected_paths"] == PINNED


def test_without_language_the_same_spec_runs_in_the_shell_environment(
    node: Repo, tmp_path: Path
) -> None:
    def drop(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    out = tmp_path / "handoff"
    assert initialize(spec_in(tmp_path, drop), out, node.root).problems == []
    assert manifest_of(out).tasks[0].environment == "shell@project"
    assert {c["environment"] for c in acceptance_checks(out)} == {"shell@project"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda t: t.update(language="cobol"),
            "Input should be 'go', 'rust', 'typescript', 'shell', 'tofu' or 'lean'",
        ),
        (lambda t: t.update(kind="lean_proof"), "belongs to a code task"),
        (lambda t: t.update(kind="documentation"), "belongs to a code task"),
    ],
)
def test_a_language_the_spec_does_not_know_or_on_another_kind_of_task_is_refused(
    tmp_path: Path, change: Any, message: str
) -> None:
    data = copy.deepcopy(SPEC)
    change(data["tasks"][0])
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    spec, problems = read_spec(path)
    assert spec is None
    assert message in " ".join(problems)


@pytest.mark.parametrize(
    "other", [{}, {"language": "go"}, {"language": "rust"}], ids=["no language", "go", "rust"]
)
def test_a_check_named_by_a_typescript_task_and_a_task_in_another_language_is_refused(
    tmp_path: Path, other: dict[str, str]
) -> None:
    data: dict[str, Any] = copy.deepcopy(SPEC)
    data["tasks"].append(
        {
            "id": "other",
            "kind": "code",
            "goal": "Do the other work.",
            "writable_paths": ["other/**"],
            "checks": ["unit"],
        }
        | other
    )
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    spec, problems = read_spec(path)
    assert spec is None
    assert "check unit is named by tasks of different languages" in " ".join(problems)


def test_the_golden_checks_are_the_ones_the_acceptance_file_loads() -> None:
    checks = load_json((GOLDEN / "acceptance.json").read_text())["checks"]
    assert [c["environment"] for c in checks] == ["node@26", "node@26"]


@pytest.mark.parametrize(
    "path",
    [
        f"{where}{name}"
        for where in ("", "packages/app/", "a/b/c/")
        for name in (
            "package.json",
            "package-lock.json",
            "npm-shrinkwrap.json",
            ".npmrc",
            ".npm-cache/_cacache/index-v5/ab/cd",
            "tsconfig.json",
            "tsconfig.build.json",
            "vitest.config.ts",
            "vitest.config.mts",
            "vitest.workspace.ts",
            "vite.config.js",
            "jest.config.cjs",
            ".mocharc.json",
            ".mocharc.yml",
            "babel.config.js",
            ".babelrc",
            ".swcrc",
        )
    ],
)
def test_the_package_files_and_tool_configuration_are_protected_at_any_depth_without_the_commit(
    path: str,
) -> None:
    patterns = typescript_protected(frozenset({"src/index.ts"}))
    assert any(glob_covers(pattern, path) for pattern in patterns)


@pytest.mark.parametrize(
    ("committed", "path"),
    [
        (("src/a.test.ts",), "src/a.test.ts"),
        (("src/a.test.ts",), "lib/deep/b.test.ts"),
        (("src/a.spec.ts",), "src/new.spec.ts"),
        (("src/a.test.tsx",), "src/b.test.tsx"),
        (("src/a.spec.mjs",), "src/b.spec.mjs"),
        (("src/a.test.cts",), "src/b.test.cts"),
        (("a.b.test.js",), "c.d.test.js"),
        (("test/a.ts",), "test/new/b.ts"),
        (("tests/a.ts",), "tests/b.ts"),
        (("src/__tests__/a.ts",), "src/__tests__/b.ts"),
        (("packages/app/test/a.ts",), "packages/app/test/b.ts"),
        (("test/a.ts",), "packages/app/test/b.ts"),
        (("src/__snapshots__/a.test.ts.snap",), "src/__snapshots__/a.test.ts.snap"),
        (("src/__snapshots__/a.test.ts.snap",), "lib/__snapshots__/new.snap"),
        (("src/a.snap",), "src/deep/b.snap"),
        (("src/a.snapshot",), "src/b.snapshot"),
        (("src/foo-test.ts",), "src/bar-test.ts"),
        (("src/foo_test.mjs",), "lib/bar_test.mjs"),
        (("src/test-foo.cjs",), "src/test-bar.cjs"),
        (("src/test.ts",), "lib/test.ts"),
        (("src/a.test-d.ts",), "src/b.test-d.ts"),
        (("src/__fixtures__/a.json",), "src/__fixtures__/b.json"),
        (("src/fixtures/a.json",), "packages/x/fixtures/b.json"),
        (("src/testdata/a.txt",), "src/testdata/deep/b.txt"),
        (("src/a.ts",), "vitest.setup.ts"),
        (("src/a.ts",), "packages/x/vitest.setup.mts"),
    ],
)
def test_the_test_files_and_directories_the_commit_has_are_protected(
    committed: tuple[str, ...], path: str
) -> None:
    patterns = typescript_protected(frozenset(committed))
    assert any(glob_covers(pattern, path) for pattern in patterns)


@pytest.mark.parametrize(
    ("committed", "path"),
    [
        (("src/a.test.ts",), "src/b.test.js"),
        (("src/a.test.ts",), "src/latest.ts"),
        (("src/a.ts",), "src/b.test.ts"),
        (("src/contest/a.ts",), "src/contest/b.ts"),
        (("src/testing/a.ts",), "src/testing/b.ts"),
        (("src/test-utils/a.ts",), "src/test-utils/b.ts"),
        (("test/a.ts",), "src/index.ts"),
        (("src/foo-test.ts",), "src/foo-test.json"),
        (("src/foo-test.ts",), "src/footest.ts"),
        (("src/test-foo.ts",), "src/protest-foo.ts"),
        (("src/test.ts",), "src/latest.ts"),
        (("src/a.ts",), "src/__snapshots__/b.snap"),
        (("src/a.ts",), "src/fixtures/b.json"),
        (("src/fixtures/a.json",), "src/fixture/b.json"),
        (("src/a.snap",), "src/b.snapshots"),
    ],
)
def test_a_name_that_only_looks_like_a_test_stays_writable_and_so_does_anything_not_committed(
    committed: tuple[str, ...], path: str
) -> None:
    patterns = typescript_protected(frozenset(committed))
    assert not any(glob_covers(pattern, path) for pattern in patterns)


def test_what_sits_under_node_modules_decides_nothing() -> None:
    committed = frozenset(
        {
            "src/index.ts",
            "node_modules/x/test/a.test.js",
            "packages/app/node_modules/y/tests/b.spec.ts",
        }
    )
    patterns = typescript_protected(committed)
    assert patterns == TYPESCRIPT_PROJECT_FILES
    assert not any(glob_covers(p, "test/new.ts") for p in patterns)


def test_a_typescript_held_out_check_without_protected_paths_names_the_package_files(
    node: Repo, tmp_path: Path
) -> None:
    def open_up(data: dict[str, Any]) -> None:
        data["checks"][1]["protected_paths"] = []

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, open_up), out, node.root)
    warnings = made.warnings + prepare(out, node.root).warnings
    wanted = (
        "held-out check held protects no paths, so a file a task may write, such as "
        "package.json or vitest.config.ts, can change how the hidden files run"
    )
    assert wanted in warnings
    assert not any("conftest.py" in warning for warning in warnings)


def test_the_help_states_the_typescript_defaults_and_the_limit_every_language_shares() -> None:
    plain = " ".join(
        re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output).split()
    )
    assert "language: typescript runs in node@26" in plain
    assert "a committed .npm-cache is used as it is with npm ci --offline" in plain
    assert "so a package that needs one is named in a warning" in plain
    assert "node_modules is discarded when an attempt ends, and committing it is refused" in plain
    assert "A setupFiles or globalSetup target under another name" in plain
    assert "a tsconfig extends to a file the task may write, and __mocks__ are not covered" in plain
    assert plain.count("inside the test process") == 1
    assert "In every language a check runs" in plain
    assert (
        "A check outside a Go, Rust, TypeScript, shell, tofu or Lean task without protected_paths"
        in plain
    )


def package_warnings(repo: Repo, tmp_path: Path) -> list[str]:
    made = initialize(spec_in(tmp_path), tmp_path / "handoff", repo.root)
    assert made.problems == []
    return [warning for warning in made.warnings if "node@26, but" in warning]


def lacking(what: str) -> str:
    return (
        f"task toy runs in node@26, but the pinned commit lacks {what}, so its dependencies "
        "are not installed and the worker cannot add them"
    )


def test_a_project_with_a_lockfile_and_a_committed_cache_gets_no_warning(
    node: Repo, tmp_path: Path
) -> None:
    assert package_warnings(node, tmp_path) == []


@pytest.mark.parametrize(
    ("remove", "what"),
    [
        (["package-lock.json"], "a package-lock.json at the root"),
        (["package-lock.json", ".npm-cache"], "a package-lock.json at the root"),
    ],
    ids=["no lockfile", "neither"],
)
def test_a_project_without_a_lockfile_is_warned_of(
    node: Repo, tmp_path: Path, remove: list[str], what: str
) -> None:
    for path in remove:
        node.git("rm", "-rq", path)
    node.commit("drop what the install reads")
    assert package_warnings(node, tmp_path) == [lacking(what)]


@pytest.mark.parametrize("other", ["pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb"])
def test_a_project_with_only_another_package_managers_lock_is_warned_that_relay_installs_from_npm_locks_only(
    node: Repo, tmp_path: Path, other: str
) -> None:
    node.git("rm", "-rq", "package-lock.json")
    node.write(other, "x")
    node.commit("use another package manager")
    assert package_warnings(node, tmp_path) == [
        lacking("a package-lock.json at the root")
        + f"; {other} is committed, but relay installs only from package-lock.json or "
        "npm-shrinkwrap.json"
    ]


def test_a_project_with_a_lockfile_and_no_cache_gets_no_warning(node: Repo, tmp_path: Path) -> None:
    node.git("rm", "-rq", ".npm-cache")
    node.commit("drop the cache")
    assert package_warnings(node, tmp_path) == []


def test_a_locked_package_with_an_install_script_is_named(node: Repo, tmp_path: Path) -> None:
    lock = json.loads((node.root / "package-lock.json").read_text())
    lock["packages"]["node_modules/esbuild"] = {"version": "0.25.0", "hasInstallScript": True}
    lock["packages"]["node_modules/a/node_modules/sharp"] = {"hasInstallScript": True}
    lock["packages"]["node_modules/plain"] = {"version": "1.0.0"}
    node.write("package-lock.json", json.dumps(lock))
    node.commit("a lock with install scripts")
    made = initialize(spec_in(tmp_path), tmp_path / "handoff", node.root)
    assert [w for w in made.warnings if "install script" in w] == [
        "task toy runs in node@26, and the lock lists esbuild, sharp: its install script won't run"
    ]


def test_a_lockfile_below_the_root_does_not_count(node: Repo, tmp_path: Path) -> None:
    node.git("mv", "package-lock.json", "src/package-lock.json")
    node.commit("move the lockfile")
    assert package_warnings(node, tmp_path) == [lacking("a package-lock.json at the root")]


def test_a_plain_spec_over_a_project_without_a_cache_gets_no_such_warning(
    repo: Repo, tmp_path: Path
) -> None:
    repo.write("package.json", '{"name": "bare"}\n')
    repo.commit("a project")

    def plain(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    made = initialize(spec_in(tmp_path, plain), tmp_path / "handoff", repo.root)
    assert not [warning for warning in made.warnings if "npm ci" in warning]


def test_no_typescript_default_is_built_from_a_committed_name() -> None:
    committed = frozenset({"a[1]/x.test.ts", "we?rd/test-y.js", "{b}/__tests__/z.ts", "s*/q.snap"})
    for pattern in typescript_protected(committed):
        TypeAdapter(RelativeGlob).validate_python(pattern)


def test_a_package_that_linux_will_not_install_is_not_named_for_its_install_script(
    node: Repo, tmp_path: Path
) -> None:
    lock = json.loads((node.root / "package-lock.json").read_text())
    for name, extra in {
        "mac-only": {"os": ["darwin"]},
        "win-only": {"os": ["win32"], "cpu": ["x64"]},
        "musl-only": {"libc": ["musl"], "os": ["linux"]},
        "ppc": {"cpu": ["ppc64"]},
        "not-linux": {"os": ["!linux"]},
        "both": {"os": ["linux", "darwin"], "cpu": ["arm64"], "libc": ["glibc"]},
    }.items():
        lock["packages"][f"node_modules/{name}"] = {"hasInstallScript": True, **extra}
    node.write("package-lock.json", json.dumps(lock))
    node.commit("a lock with platform packages")
    made = initialize(spec_in(tmp_path), tmp_path / "handoff", node.root)
    said = [w for w in made.warnings if "install script" in w]
    assert said == [
        "task toy runs in node@26, and the lock lists both, esbuild: its install script won't run"
    ]


CHROMIUM_ONLY = """import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
"""
ALL_THREE = CHROMIUM_ONLY.replace(
    '{ name: "chromium", use: { ...devices["Desktop Chrome"] } }',
    '{ name: "chromium", use: { ...devices["Desktop Chrome"] } },\n'
    '    { name: "firefox", use: { ...devices["Desktop Firefox"] } },\n'
    '    { name: "webkit", use: { ...devices["Desktop Safari"] } }',
)


def browser_task(data: dict[str, Any]) -> None:
    for task in data["tasks"]:
        task["language"] = "typescript@26-browser"


def test_a_config_with_only_chromium_is_accepted_in_the_browser_environment(
    node: Repo, tmp_path: Path
) -> None:
    node.write("playwright.config.ts", CHROMIUM_ONLY)
    node.commit("add the config")
    made = initialize(spec_in(tmp_path, browser_task), tmp_path / "handoff", node.root)
    assert made.problems == []
    environments = {c["environment"] for c in acceptance_checks(tmp_path / "handoff")}
    assert environments == {"node@26-browser"}


def test_a_config_with_firefox_or_webkit_projects_is_refused_naming_each(
    node: Repo, tmp_path: Path
) -> None:
    node.write("playwright.config.ts", ALL_THREE)
    node.commit("add the config")
    made = initialize(spec_in(tmp_path, browser_task), tmp_path / "handoff", node.root)
    tail = "remove the project, or its task cannot run its tests (toy)"
    assert made.problems == [
        f"playwright.config.ts has a project that needs {name}, and node@26-browser has only "
        f"Chromium: {tail}"
        for name in ("Firefox", "WebKit")
    ]


def test_a_commented_out_browser_project_is_not_refused(node: Repo, tmp_path: Path) -> None:
    commented = CHROMIUM_ONLY.replace(
        "  projects:", '  // { name: "firefox", use: devices["Desktop Firefox"] },\n  projects:'
    )
    node.write("playwright.config.ts", commented)
    node.commit("add the config")
    made = initialize(spec_in(tmp_path, browser_task), tmp_path / "handoff", node.root)
    assert made.problems == []


def test_the_same_config_is_not_looked_at_for_a_task_in_plain_node(
    node: Repo, tmp_path: Path
) -> None:
    node.write("playwright.config.ts", ALL_THREE)
    node.commit("add the config")
    made = initialize(spec_in(tmp_path), tmp_path / "handoff", node.root)
    assert made.problems == []


def playwright_check(data: dict[str, Any]) -> None:
    data["checks"][0]["argv"] = ["npx", "playwright", "test", "tests/cart.spec.js"]


def test_a_playwright_check_in_plain_node_is_refused_naming_the_browser_language(
    node: Repo, tmp_path: Path
) -> None:
    made = initialize(spec_in(tmp_path, playwright_check), tmp_path / "handoff", node.root)
    assert made.problems == [
        "check unit runs playwright test, and node@26 has no browser: give task toy "
        "language: typescript@26-browser"
    ]


def test_a_playwright_check_in_the_browser_language_is_accepted(node: Repo, tmp_path: Path) -> None:
    def change(data: dict[str, Any]) -> None:
        browser_task(data)
        playwright_check(data)

    made = initialize(spec_in(tmp_path, change), tmp_path / "handoff", node.root)
    assert made.problems == []


def test_the_install_warnings_name_the_environment_the_task_runs_in(
    node: Repo, tmp_path: Path
) -> None:
    node.git("rm", "--quiet", "package-lock.json")
    node.git("commit", "--quiet", "--message", "drop the lock")
    made = initialize(spec_in(tmp_path, browser_task), tmp_path / "handoff", node.root)
    assert any("task toy runs in node@26-browser, but" in w for w in made.warnings)

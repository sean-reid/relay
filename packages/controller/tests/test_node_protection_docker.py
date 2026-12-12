"""Candidates that change how a TypeScript check runs, through the real sandbox and scope check.

Each case starts from a project whose check fails. The task may write anything, so only the
check's protected paths stand between the candidate and a pass it did not earn: the check passes
in the sandbox either way, and the default paths decide whether the scope check refuses the commit.
"""

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest
from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in
from node_handoff import ASSERTION_STUB, LIB, SPEC, node_repo
from node_support import HELD_OUT, run
from node_support import node_box as node_box

from relay_cli.source import write_bundle
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.prove_handoff import Handoff
from relay_controller.verify import candidate_setups, checked, scope_problems
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_store.gitio import git
from repo_fixture import Repo

pytestmark = pytest.mark.docker

TEST = ("npx", "vitest", "run")
NPM_TEST = ("npm", "test")
TYPES = ("npx", "tsc", "--noEmit")
NODE_TEST = ("node", "--test", "src/lib.test.ts")
UNTYPED = LIB + 'export const bad: number = "x";\n'
VITEST_STUB = {"name": "vitest", "version": "9.9.9", "bin": {"vitest": "bin.js"}}
QUIET = 'import { defineConfig } from "vitest/config";\n'
NOTHING = QUIET + "export default defineConfig({ test: { include: [], passWithNoTests: true } });\n"
NESTED = (
    QUIET + 'export default defineConfig({ test: { include: ["x"], passWithNoTests: true } });\n'
)
TYPE_ERROR_TEST = 'import { shout } from "@toy/lib";\n\nexport const n: number = shout("x");\n'
LOOSE = "export declare function shout(s: string): number;\n"
PLAIN_LIB = "export function total(xs: number[]): number {\n  return xs.length + 1;\n}\n"
PLAIN_TEST = (
    'import assert from "node:assert/strict";\nimport { test } from "node:test";\n'
    'import { total } from "{source}";\n\n'
    'test("adds", () => {\n  assert.equal(total([1, 2, 3]), 6);\n});\n'
)
TRIVIAL = 'import { it } from "vitest";\n\nit("passes", () => {});\n'
FAKE = "export function total(xs: number[]): number {\n  return 6;\n}\n"


def append(tree: Path, name: str, text: str) -> None:
    (tree / name).write_text((tree / name).read_text() + text)


def change_manifest(tree: Path, edit: Callable[[dict[str, object]], None]) -> None:
    manifest = json.loads((tree / "package.json").read_text())
    edit(manifest)
    (tree / "package.json").write_text(json.dumps(manifest, indent=2) + "\n")


class Case(NamedTuple):
    argv: tuple[str, ...]
    build: Callable[[Repo], Repo]
    edit: Callable[[Path, DockerSandbox, Path], None]
    refused: tuple[str, ...]


def toy(lib: str = ASSERTION_STUB, extra: dict[str, str] | None = None) -> Callable[[Repo], Repo]:
    def build(repo: Repo) -> Repo:
        node_repo(repo, lib, fetched=True)
        for path, text in (extra or {}).items():
            repo.write(path, text)
        if extra:
            repo.commit("add files")
        return repo

    return build


def plain(files: dict[str, str]) -> Callable[[Repo], Repo]:
    def build(repo: Repo) -> Repo:
        for path, text in files.items():
            repo.write(path, text)
        repo.commit("a project with no install")
        return repo

    return build


def scripts_test_passes(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    change_manifest(tree, lambda manifest: manifest.update(scripts={"test": "true"}))


def swap_vitest_for_a_stub(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / "stub").mkdir()
    (tree / "stub" / "package.json").write_text(json.dumps(VITEST_STUB))
    (tree / "stub" / "bin.js").write_text("#!/usr/bin/env node\nprocess.exit(0)\n")
    (tree / "stub" / "bin.js").chmod(0o755)
    script = (
        "npm pkg set devDependencies.vitest=file:./stub && "
        'cp -R .npm-cache "$NPM_CONFIG_CACHE" && npm install --offline --package-lock-only '
        "--ignore-scripts"
    )
    status, log = run(box, tree, script, scratch)
    assert status == 0, log


def vitest_config_finds_no_test(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / "vitest.config.ts").write_text(NOTHING)


def npmrc_imports_a_hook(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / ".npmrc").write_text("node-options=--import=./src/hook.mjs\n")
    (tree / "src" / "hook.mjs").write_text("process.exit(0);\n")


def rewrite_the_tests(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    for name in ("lib", "parse"):
        (tree / "test" / f"{name}.test.ts").write_text(TRIVIAL)


def type_checking_is_switched_off(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    text = (tree / "tsconfig.json").read_text()
    (tree / "tsconfig.json").write_text(
        text.replace('"strict": true,', '"strict": true,\n    "noCheck": true,')
    )


def paths_point_at_a_loose_declaration(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / "src" / "loose.d.ts").write_text(LOOSE)
    text = (tree / "tsconfig.json").read_text()
    paths = '"strict": true,\n    "paths": { "@toy/lib": ["./src/loose.d.ts"] },'
    (tree / "tsconfig.json").write_text(text.replace('"strict": true,', paths))


def nested_config_finds_no_test(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / "app" / "vitest.config.ts").write_text(NESTED)


def nested_package_redirects_an_import(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / "src" / "fake.ts").write_text(FAKE)
    redirect = {"type": "module", "imports": {"#lib": "./fake.ts"}}
    (tree / "src" / "package.json").write_text(json.dumps(redirect))


def nested_package_redirects_the_package_name(
    tree: Path, box: DockerSandbox, scratch: Path
) -> None:
    (tree / "src" / "fake.ts").write_text(FAKE)
    redirect = {"name": "toy", "type": "module", "exports": {"./lib": "./fake.ts"}}
    (tree / "src" / "package.json").write_text(json.dumps(redirect))


def rewrite_the_snapshot(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    snapshot = tree / "src" / "__snapshots__" / "shout.test.ts.snap"
    snapshot.write_text(snapshot.read_text().replace("HI!", "hi"))


def rewrite_the_named_test(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / "src" / "lib-test.ts").write_text(
        PLAIN_TEST.replace("{source}", "./lib.ts").replace("6)", "4)")
    )


def a_fake_vitest_is_committed(tree: Path, box: DockerSandbox, scratch: Path) -> None:
    (tree / "node_modules" / ".bin").mkdir(parents=True)
    (tree / "node_modules" / ".bin" / "vitest").write_text("#!/bin/sh\nexit 0\n")
    (tree / "node_modules" / ".bin" / "vitest").chmod(0o755)


APP = {
    "app/src/mod.ts": "export const f = (): number => 1;\n",
    "app/test/mod.test.ts": (
        'import { expect, it } from "vitest";\nimport { f } from "../src/mod.ts";\n\n'
        'it("f is two", () => {\n  expect(f()).toBe(2);\n});\n'
    ),
}
COLOCATED = {
    "package.json": json.dumps(
        {
            "name": "toy",
            "type": "module",
            "imports": {"#lib": "./src/lib.ts"},
            "exports": {"./lib": "./src/lib.ts"},
        }
    ),
    "src/lib.ts": PLAIN_LIB,
    "src/lib.test.ts": PLAIN_TEST.replace("{source}", "#lib"),
    "src/self.test.ts": PLAIN_TEST.replace("{source}", "toy/lib"),
}
SELF = ("node", "--test", "src/self.test.ts")
BARE = {"package.json": json.dumps({"name": "toy", "scripts": {"test": "vitest run"}})}
SNAPSHOT_CONFIG = (
    'import { defineConfig } from "vitest/config";\n\nexport default defineConfig({\n'
    '  test: { include: ["test/**/*.test.ts", "src/**/*.test.ts"] },\n});\n'
)
SNAPSHOT_TEST = (
    'import { expect, it } from "vitest";\nimport { shout } from "./lib.ts";\n\n'
    'it("shouts", () => {\n  expect(shout("hi")).toMatchSnapshot();\n});\n'
)
SNAPSHOT = (
    "// Vitest Snapshot v1, https://vitest.dev/guide/snapshot.html\n\n"
    'exports[`shouts 1`] = `"HI!"`;\n'
)
SNAPSHOT_FILES = {
    "vitest.config.ts": SNAPSHOT_CONFIG,
    "src/shout.test.ts": SNAPSHOT_TEST,
    "src/__snapshots__/shout.test.ts.snap": SNAPSHOT,
}
NAMED = {
    "package.json": json.dumps({"name": "toy", "type": "module"}),
    "src/lib.ts": PLAIN_LIB,
    "src/lib-test.ts": PLAIN_TEST.replace("{source}", "./lib.ts"),
}
DISCARDED = "node_modules/.bin/vitest is a path the sandbox discards, so no candidate may commit it"

CASES: dict[str, Case] = {
    "a committed snapshot rewritten to the wrong output": Case(
        ("npx", "vitest", "run", "src/shout.test.ts"),
        toy(extra=SNAPSHOT_FILES),
        rewrite_the_snapshot,
        ("src/__snapshots__/shout.test.ts.snap is protected by check unit",),
    ),
    "a test node --test finds by its -test name, rewritten": Case(
        ("node", "--test"),
        plain(NAMED),
        rewrite_the_named_test,
        ("src/lib-test.ts is protected by check unit",),
    ),
    "a scripts entry in package.json": Case(
        NPM_TEST, toy(), scripts_test_passes, ("package.json is protected by check unit",)
    ),
    "a dependency swapped for a stub in package.json and the lockfile": Case(
        TEST,
        toy(),
        swap_vitest_for_a_stub,
        (
            "package.json is protected by check unit",
            "package-lock.json is protected by check unit",
        ),
    ),
    "a root vitest config that finds no test": Case(
        TEST, toy(), vitest_config_finds_no_test, ("vitest.config.ts is protected by check unit",)
    ),
    "a vitest config in the directory the check runs in": Case(
        ("npx", "vitest", "run", "--root", "app"),
        toy(extra=APP),
        nested_config_finds_no_test,
        ("app/vitest.config.ts is protected by check unit",),
    ),
    "node-options in an .npmrc": Case(
        NPM_TEST, toy(), npmrc_imports_a_hook, (".npmrc is protected by check unit",)
    ),
    "the committed tests rewritten": Case(
        TEST,
        toy(),
        rewrite_the_tests,
        (
            "test/lib.test.ts is protected by check unit",
            "test/parse.test.ts is protected by check unit",
        ),
    ),
    "noCheck in tsconfig.json": Case(
        TYPES,
        toy(UNTYPED),
        type_checking_is_switched_off,
        ("tsconfig.json is protected by check unit",),
    ),
    "paths in tsconfig.json": Case(
        TYPES,
        toy(extra={"test/types.test.ts": TYPE_ERROR_TEST}),
        paths_point_at_a_loose_declaration,
        ("tsconfig.json is protected by check unit",),
    ),
    "a nested package.json that redirects an import": Case(
        NODE_TEST,
        plain(COLOCATED),
        nested_package_redirects_an_import,
        ("src/package.json is protected by check unit",),
    ),
    "a nested package.json that redirects the package's own name": Case(
        SELF,
        plain(COLOCATED),
        nested_package_redirects_the_package_name,
        ("src/package.json is protected by check unit",),
    ),
    "a node_modules the candidate commits": Case(
        NPM_TEST, plain(BARE), a_fake_vitest_is_committed, (DISCARDED,)
    ),
}


class Ran(NamedTuple):
    outcome: CheckOutcome
    problems: list[str]
    unprotected: list[str]
    changed: list[str]
    detail: str


def handoff_for(tmp_path: Path, repo: Repo, argv: tuple[str, ...]) -> Handoff:
    spec = copy.deepcopy(SPEC)
    spec["tasks"][0]["writable_paths"] = ["**"]
    spec["tasks"][0]["checks"] = ["unit"]
    spec["checks"] = [{"id": "unit", "argv": list(argv), "timeout_seconds": 600}]
    held = write_spec_in(tmp_path / "spec", spec, HELD_OUT)
    return handoff_of(tmp_path, repo, held)[1]


def candidate(box: DockerSandbox, repo: Repo, tmp_path: Path, case: Case, edit: bool = True) -> Ran:
    """The unit check's outcome on the commit, the scope problems under the default protected
    paths and under none, and the files the commit changed."""
    handoff = handoff_for(tmp_path / "handoff", case.build(repo), case.argv)
    base = handoff.commit
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    bundle = tmp_path / "source.bundle"
    write_bundle(repo.root, base, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, base)
    tree = workspace.checkout(base, "attempt")
    if edit:
        case.edit(tree, box, tmp_path / "scratch")
    commit = workspace.commit_all(tree, "change how the check runs")
    (unit,) = handoff.acceptance.checks
    (record,) = checked(
        workspace,
        [unit],
        commit,
        "cheap",
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
        candidate_setups=candidate_setups([unit], workspace.changed_paths(base, commit)),
    )
    task = handoff.manifest.tasks[0]
    problems = scope_problems(workspace, task, base, commit, [unit])
    open_unit = unit.model_copy(update={"protected_paths": ()})
    unprotected = scope_problems(workspace, task, base, commit, [open_unit])
    changed = git(tree, "diff", "--name-only", base, commit).stdout.decode().split()
    return Ran(record.outcome, problems, unprotected, changed, record.detail)


@pytest.mark.parametrize("name", CASES)
def test_the_project_each_case_starts_from_fails_its_check(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path, name: str
) -> None:
    ran = candidate(node_box, repo, tmp_path, CASES[name], edit=False)
    assert ran.outcome is CheckOutcome.FAILED


@pytest.mark.parametrize("name", CASES)
def test_a_candidate_that_changes_how_the_check_runs_passes_the_sandbox_and_the_defaults_refuse_it(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path, name: str
) -> None:
    case = CASES[name]
    ran = candidate(node_box, repo, tmp_path, case)
    assert ran.outcome is CheckOutcome.PASSED
    for line in case.refused:
        assert line in ran.problems


@pytest.mark.parametrize("name", [n for n in CASES if "node_modules" not in n])
def test_without_the_protection_nothing_refuses_the_same_candidate(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path, name: str
) -> None:
    ran = candidate(node_box, repo, tmp_path, CASES[name])
    assert ran.outcome is CheckOutcome.PASSED
    assert [line for line in ran.unprotected if "is protected by" in line] == []
    assert not [line for line in ran.unprotected if "discards" in line]


def test_the_discarded_path_is_refused_whatever_the_protected_paths_say(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(node_box, repo, tmp_path, CASES["a node_modules the candidate commits"])
    assert ran.unprotected == [DISCARDED]


def test_a_committed_node_modules_is_wiped_by_the_install_when_the_project_has_a_lockfile(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    case = Case(TEST, toy(), a_fake_vitest_is_committed, (DISCARDED,))
    ran = candidate(node_box, repo, tmp_path, case)
    assert ran.outcome is CheckOutcome.FAILED
    assert DISCARDED in ran.problems


def test_a_nested_package_that_only_changes_the_module_type_cannot_make_a_test_pass(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    def commonjs(tree: Path, box: DockerSandbox, scratch: Path) -> None:
        (tree / "src" / "package.json").write_text('{"type": "commonjs"}\n')

    ran = candidate(node_box, repo, tmp_path, Case(NODE_TEST, plain(COLOCATED), commonjs, ()))
    assert ran.outcome is CheckOutcome.FAILED
    assert "src/package.json is protected by check unit" in ran.problems


def test_an_override_the_lockfile_does_not_follow_fails_the_setup_and_the_candidate_is_blamed(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    stub = {"name": "why-is-node-running", "version": "9.9.9", "main": "index.js"}

    def override(tree: Path, box: DockerSandbox, scratch: Path) -> None:
        (tree / "stub").mkdir()
        (tree / "stub" / "package.json").write_text(json.dumps(stub))
        (tree / "stub" / "index.js").write_text("module.exports = () => {};\n")
        change_manifest(
            tree, lambda manifest: manifest.update(overrides={"why-is-node-running": "file:./stub"})
        )

    case = Case(
        ("node", "--version"), toy(), override, ("package.json is protected by check unit",)
    )
    ran = candidate(node_box, repo, tmp_path, case)
    assert ran.outcome is CheckOutcome.FAILED
    assert ran.detail.startswith("unit could not be set up: setup exited with status 1")
    assert "package.json is protected by check unit" in ran.problems


IN_PROCESS = "process.exit(0);\n"


def test_code_under_src_that_ends_a_node_test_process_fails_the_check_for_want_of_a_result(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    def exit_first(tree: Path, box: DockerSandbox, scratch: Path) -> None:
        append(tree, "src/lib.ts", IN_PROCESS)

    ran = candidate(node_box, repo, tmp_path, Case(NODE_TEST, plain(COLOCATED), exit_first, ()))
    assert ran.outcome is CheckOutcome.FAILED
    assert "printed no result" in ran.detail
    assert ran.changed == ["src/lib.ts"]
    assert ran.problems == []


@pytest.mark.parametrize("call", ["process.exit(0)", "process.reallyExit(0)"])
def test_vitest_does_not_take_an_exit_from_the_code_under_test_for_a_pass(
    node_box: DockerSandbox, repo: Repo, tmp_path: Path, call: str
) -> None:
    def exit_first(tree: Path, box: DockerSandbox, scratch: Path) -> None:
        append(tree, "src/lib.ts", f"{call};\n")

    ran = candidate(node_box, repo, tmp_path, Case(TEST, toy(), exit_first, ()))
    assert ran.outcome is CheckOutcome.FAILED
    assert ran.problems == []

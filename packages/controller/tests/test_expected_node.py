from pathlib import Path

import pytest
from expected_support import listed

from relay_controller.expected_node import names_in
from relay_domain.environments import NODE

VITEST = 'import { describe, it, test, expect } from "vitest";\n'
NODE_TEST = 'import { test, describe, it } from "node:test";\n'
RUN = ("npx", "vitest", "run")


def test_calls_with_a_plain_string_name_are_listed() -> None:
    source = VITEST + "it(\"adds\", () => {});\ntest('two', async () => {});\n"
    assert names_in(source) == ["adds", "two"]


def test_describe_blocks_name_their_tests() -> None:
    source = VITEST + (
        'describe("lib", () => {\n'
        '  it("adds", () => {});\n'
        '  describe("inner", function () {\n    it("deep", () => {});\n  });\n'
        "});\n"
        'it("after", () => {});\n'
    )
    assert names_in(source) == ["lib > adds", "lib > inner > deep", "after"]


@pytest.mark.parametrize(
    "call",
    [
        'it.skip("a", () => {});',
        'it.todo("a");',
        'test.skip("a", () => {});',
        'it.each([1, 2])("a %s", () => {});',
        'it.skipIf(true)("a", () => {});',
        'it.concurrent("a", () => {});',
        'it.fails("a", () => {});',
        'it("a" + "b", () => {});',
        "it(`a`, () => {});",
        "it(name, () => {});",
        'it("a\\n", () => {});',
        'it("a", { skip: true }, () => {});',
        'it("a")',
        "it(() => {});",
        'foo.it("a", () => {});',
        'function run() { it("a", () => {}); }',
        'for (const x of xs) { it("a", () => {}); }',
        'if (cond) { it("a", () => {}); }',
        'if (cond) it("a", () => {});',
        'describe.skip("g", () => { it("a", () => {}); });',
        'describe.each([1])("g", () => { it("a", () => {}); });',
        'describe(name, () => { it("a", () => {}); });',
        'describe("g", (ctx) => { it("a", () => {}); });',
        'describe("g", () => { function f() { it("a", () => {}); } });',
        'const x = [it("a", () => {})];',
        '// it("a", () => {});',
        '/* it("a", () => {}); */',
        'const s = "it(\\"a\\", () => {});";',
        'const t = `it("a", () => {});`;',
        'const u = `${ "x" } it("a", () => {});`;',
        'const r = /"/; const q = "it(\'a\', () => {});";',
    ],
)
def test_what_the_runner_may_not_run_or_cannot_be_named_is_left_out(call: str) -> None:
    assert names_in(VITEST + call + "\n") == []


def test_a_file_that_returns_at_its_top_level_lists_nothing() -> None:
    source = NODE_TEST + 'if (process.argv.length > 0) return;\ntest("a", () => {});\n'
    assert names_in(source) == []
    inside = NODE_TEST + 'function f() { return 1; }\ntest("a", () => { return; });\n'
    assert names_in(inside) == ["a"]


FUNCTIONS = [
    "function f(): number { return 1; }",
    "function f<T>(x: T): Array<T> { return [x]; }",
    "function f(x: number): { a: number } { return { a: x }; }",
    "async function f(): Promise<void> { return; }",
    "function* f(): Generator<number> { return 1; }",
    "async function* f(): AsyncGenerator<number> { return; }",
    "const f = (x: number): number => { return x; };",
    "const f = async <T,>(x: T): Promise<T> => { return x; };",
    "const f = (): (() => void) => { return () => {}; };",
    "class A { m(): number { return 1; } get x(): number { return 2; } async n() { return; } }",
    "class A { static async *g(): AsyncGenerator<number> { return; } }",
    "const o = { m(): string { return ''; }, get y(): number { return 1; } };",
    "const f = function (x: number): number { return x; };",
]


@pytest.mark.parametrize("function", FUNCTIONS)
def test_a_return_inside_any_form_of_function_does_not_drop_the_file(function: str) -> None:
    assert names_in(NODE_TEST + function + '\ntest("a", () => {});\n') == ["a"]


def test_a_typed_vitest_file_keeps_its_tests_and_its_describe_blocks() -> None:
    source = VITEST + (
        "function total(xs: number[]): number { return xs.length; }\n"
        "describe('lib', () => {\n"
        "  const make = (): { a: number } => { return { a: 1 }; };\n"
        "  it('adds', async (): Promise<void> => { return; });\n"
        "});\n"
        "it('after', () => {});\n"
    )
    assert names_in(source) == ["lib > adds", "after"]


@pytest.mark.parametrize(
    "exit",
    [
        "if (!process.env.X) { return; }",
        "for await (const x of y) { process.exit(0); }",
        "for (const x of y) { return; }",
        "try { process.exit(0); } catch (e: unknown) { return; }",
        "switch (x) { case 1: { return; } }",
        "while (a) { if (b) { process.kill(process.pid); } }",
        "const x = cond ? { a: 1 } : { b: 2 }; return;",
    ],
)
def test_an_exit_outside_a_function_still_drops_the_file(exit: str) -> None:
    assert names_in(NODE_TEST + exit + '\ntest("a", () => {});\n') == []


def test_a_file_that_uses_only_leaves_every_test_out() -> None:
    source = VITEST + 'it("a", () => {});\nit.only("b", () => {});\n'
    assert names_in(source) == []


def test_calls_the_file_does_not_import_are_left_out() -> None:
    assert names_in('it("a", () => {});\n') == []
    assert names_in('import { expect } from "vitest";\nit("a", () => {});\n') == []
    assert names_in('import { it } from "other";\nit("a", () => {});\n') == []


def test_imports_under_another_name_and_commonjs_forms_are_followed() -> None:
    assert names_in('import { it as spec } from "vitest";\nspec("a", () => {});\n') == ["a"]
    assert names_in('import test from "node:test";\ntest("a", () => {});\n') == ["a"]
    assert names_in('const { test } = require("node:test");\ntest("a", () => {});\n') == ["a"]
    assert names_in('const test = require("node:test");\ntest("a", () => {});\n') == ["a"]
    assert names_in('const { it: spec } = require("node:test");\nspec("a", () => {});\n') == ["a"]


def test_a_regular_expression_with_a_quote_does_not_desync_the_lexer() -> None:
    source = (
        VITEST
        + 'const re = /["\']/g;\nit("real", () => {});\nconst d = 4 / 2 / 1;\nit("two", () => {});\n'
    )
    assert names_in(source) == ["real", "two"]


def test_a_template_with_nested_templates_is_skipped_whole() -> None:
    source = VITEST + 'const t = `a ${ `b ${ 1 } it("x", () => {})` } c`;\nit("real", () => {});\n'
    assert names_in(source) == ["real"]


def files(**extra: str) -> dict[str, str]:
    return {"test/a.test.ts": VITEST + 'it("a", () => {});\n', **extra}


def test_default_include_patterns_pick_the_files(tmp_path: Path) -> None:
    tree = files(
        **{
            "src/b.spec.mjs": VITEST + 'it("b", () => {});\n',
            "src/c.ts": VITEST + 'it("c", () => {});\n',
            "src/d.test.json": VITEST + 'it("d", () => {});\n',
            "node_modules/x/e.test.js": VITEST + 'it("e", () => {});\n',
            "dist/f.test.js": VITEST + 'it("f", () => {});\n',
        }
    )
    assert listed(tmp_path, tree, RUN, NODE) == ["src/b.spec.mjs::b", "test/a.test.ts::a"]


def test_a_config_with_include_patterns_picks_the_files(tmp_path: Path) -> None:
    config = 'import { defineConfig } from "vitest/config";\nexport default defineConfig({ test: { include: ["test/**/*.test.ts"] } });\n'
    tree = files(**{"vitest.config.ts": config, "src/b.test.ts": VITEST + 'it("b", () => {});\n'})
    assert listed(tmp_path, tree, RUN, NODE) == ["test/a.test.ts::a"]


@pytest.mark.parametrize(
    "config",
    [
        "export default { test: { exclude: ['x'] } };",
        "export default { test: { globals: true } };",
        "export default { test: { projects: [] } };",
        "export default { test: { typecheck: { enabled: true } } };",
        "export default { test: { include: ['**/*.{test,spec}.ts'] } };",
        "export default { test: { include: pattern } };",
        "export default { test: { root: 'sub' } };",
    ],
)
def test_a_config_the_lister_cannot_read_gives_no_list(tmp_path: Path, config: str) -> None:
    assert listed(tmp_path, files(**{"vitest.config.ts": config}), RUN, NODE) is None


def test_a_workspace_file_gives_no_list(tmp_path: Path) -> None:
    assert (
        listed(tmp_path, files(**{"vitest.workspace.ts": "export default [];"}), RUN, NODE) is None
    )


def test_path_filters_narrow_by_substring(tmp_path: Path) -> None:
    tree = files(**{"test/b.test.ts": VITEST + 'it("b", () => {});\n'})
    assert listed(tmp_path / "1", tree, (*RUN, "test/b.test.ts"), NODE) == ["test/b.test.ts::b"]
    assert listed(tmp_path / "2", tree, (*RUN, "./test/a"), NODE) == ["test/a.test.ts::a"]
    assert listed(tmp_path / "3", tree, (*RUN, "--reporter=verbose", "nothing"), NODE) == []
    assert listed(tmp_path / "4", tree, ("vitest", "run", "--reporter=verbose"), NODE) == [
        "test/a.test.ts::a",
        "test/b.test.ts::b",
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        ("-t", "adds"),
        ("--testNamePattern=adds",),
        ("--changed",),
        ("--shard=1/2",),
        ("--project", "x"),
        ("--dir", "src"),
        ("--root=sub",),
        ("--config", "other.ts"),
        ("-c", "other.ts"),
        ("--typecheck",),
        ("--exclude", "x"),
    ],
)
def test_a_vitest_option_that_selects_by_anything_else_gives_no_list(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    assert listed(tmp_path, files(), (*RUN, *arguments), NODE) is None


def test_only_trusted_files_are_read(tmp_path: Path) -> None:
    tree = files(**{"test/b.test.ts": VITEST + 'it("b", () => {});\n'})
    assert listed(tmp_path / "a", tree, RUN, NODE, protected=("test/a.test.ts",)) == [
        "test/a.test.ts::a"
    ]
    assert listed(tmp_path / "b", tree, RUN, NODE, protected=(), landed=("test/b.test.ts",)) == [
        "test/b.test.ts::b"
    ]
    assert listed(tmp_path / "c", tree, RUN, NODE, protected=()) == []


def test_node_test_lists_the_files_it_is_given(tmp_path: Path) -> None:
    tree = {
        "test/a.test.mjs": NODE_TEST + 'test("a", () => {});\n',
        "test/b.test.mjs": NODE_TEST + 'describe("g", () => { it("b", () => {}); });\n',
    }
    run = ("node", "--test", "--test-reporter=spec")
    assert listed(tmp_path / "1", tree, (*run, "test/a.test.mjs"), NODE) == ["test/a.test.mjs::a"]
    assert listed(tmp_path / "2", tree, (*run, "test/a.test.mjs", "test/b.test.mjs"), NODE) == [
        "test/a.test.mjs::a"
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        ("test",),
        ("test/*.test.mjs",),
        ("missing.test.mjs",),
        ("--test-name-pattern=a", "test/a.test.mjs"),
        ("--test-skip-pattern=a", "test/a.test.mjs"),
        ("--test-only", "test/a.test.mjs"),
        ("--test-shard=1/2", "test/a.test.mjs"),
        ("--watch", "test/a.test.mjs"),
    ],
)
def test_node_test_without_named_files_or_with_a_filter_gives_no_list(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    tree = {"test/a.test.mjs": NODE_TEST + 'test("a", () => {});\n'}
    assert listed(tmp_path, tree, ("node", "--test", *arguments), NODE) is None


def test_a_bare_node_test_lists_the_files_its_default_search_runs(tmp_path: Path) -> None:
    source = NODE_TEST + 'test("a", () => {});\n'
    tree = {
        "test/a.test.mjs": source,
        "src/b.test.mjs": source,
        "c_test.mjs": source,
        "notatest.mjs": source,
        "x.test.ts": source,
        "node_modules/m/y.test.mjs": source,
        ".hidden/z.test.mjs": source,
    }
    assert listed(tmp_path, tree, ("node", "--test"), NODE) == [
        "c_test.mjs::a",
        "src/b.test.mjs::a",
        "test/a.test.mjs::a",
    ]


def test_node_test_leaves_nested_tests_out_because_it_prints_only_their_own_title() -> None:
    source = NODE_TEST + (
        'test("top", () => {});\n'
        'describe("g", () => { it("b", () => {}); describe("h", () => { it("c", () => {}); }); });\n'
    )
    assert names_in(source, nested=False) == ["top"]
    assert names_in(source) == ["top", "g > b", "g > h > c"]


@pytest.mark.parametrize(
    "config",
    [
        "import base from './base';\nexport default { test: { include: ['test/**'] } };",
        "const base = require('./base');\nexport default { test: { include: ['test/**'] } };",
        "import './setup';\nexport default { test: { include: ['test/**'] } };",
        "export default { ...base, test: { include: ['test/**'] } };",
        "export default { test: { ...shared, include: ['test/**'] } };",
        "export default mergeConfig(base, { test: { include: ['test/**'] } });",
        "export default { test: { name: 'unit', include: ['test/**'] } };",
        "export default { test: { setupFiles: ['./setup.ts'] } };",
        "export default { test: { globalSetup: './global.ts' } };",
    ],
)
def test_a_config_that_borrows_from_elsewhere_or_sets_up_the_run_gives_no_list(
    tmp_path: Path, config: str
) -> None:
    assert listed(tmp_path, files(**{"vitest.config.ts": config}), RUN, NODE) is None


def test_only_test_include_counts_as_the_include_list(tmp_path: Path) -> None:
    mixed = (
        "export default { test: { include: ['test/**/*.ts'], coverage: { include: ['x/**'] } } };"
    )
    swapped = (
        "export default { test: { include: ['nothing/**'], coverage: { include: ['test/**'] } } };"
    )
    plain = "export default { test: { coverage: { include: ['src/**'] } } };"
    for name, config, expected in (
        ("a", plain, ["test/a.test.ts::a"]),
        ("b", mixed, ["test/a.test.ts::a"]),
        ("c", swapped, []),
    ):
        found = listed(tmp_path / name, files(**{"vitest.config.ts": config}), RUN, NODE)
        assert found == expected


@pytest.mark.parametrize(
    "name", ["vitest.workspace.json", "vitest.workspace.ts", "vitest.projects.js"]
)
def test_every_vitest_workspace_file_gives_no_list(tmp_path: Path, name: str) -> None:
    assert listed(tmp_path, files(**{name: "[]"}), RUN, NODE) is None


def test_a_closing_jsx_tag_does_not_shift_what_follows_it() -> None:
    source = VITEST + 'const view = <a><b>text</b>{"x"}</a>;\nit("real", () => {});\n'
    assert names_in(source) == []
    assert names_in(VITEST + 'const x = <Foo a={1} />;\nit("real", () => {});\n') == []


def test_the_bare_module_name_test_is_not_an_import_of_the_runner() -> None:
    assert names_in('import { it } from "test";\nit("a", () => {});\n') == []

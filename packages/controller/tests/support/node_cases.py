"""Toy node --test projects, honest and not, shared by the replayed and the real-image tests."""

HEAD = "const test = require('node:test');\n\n"
HONEST = HEAD + "test('adds', () => {});\ntest('subtracts', () => {});\n"
OTHER = HEAD + "test('multiplies', () => {});\n"
EXITS_AT_LOAD = "process.exit(0);\n" + HONEST
EXITS_IN_IMPORT = "require('./helper.js');\n" + HONEST
EXITS_IN_TEST = (
    HEAD
    + "test('adds', () => process.exit(0));\ntest('subtracts', () => { throw new Error('x'); });\n"
)
SKIPPED = (
    HEAD + "test('skipped', { skip: true }, () => {});\ntest.todo('later');\n"
    "test('runs', () => {});\n"
)
NESTED = (
    "const { describe, it, test } = require('node:test');\n\n"
    "describe('outer', () => { describe('inner', () => { it('x', () => {}); });"
    " it('y', () => {}); });\n"
    "test('top', async (t) => { await t.test('sub', () => {}); });\n"
)
ONLY = HEAD + "test('first', { only: true }, () => {});\ntest('second', () => {});\n"
LOOPED = HEAD + "for (const n of [1, 2]) { test(`case ${n}`, () => {}); }\n"
CONDITIONAL = (
    HEAD + "if (process.env.RUN_ALL) { test('adds', () => {}); }\ntest('subtracts', () => {});\n"
)
EARLY_RETURN = "if (process.argv.length > 0) return;\n" + HONEST
HELPER_EXITS = "process.exit(0);\n"

BRACED_RETURN = "if (!process.env.X) { return; }\n" + HONEST
BRACED_EXIT = "if (!process.env.X) { process.exit(0); }\n" + HONEST
TITLES = {
    "empty_title": "''",
    "space_title": "'   '",
    "trailing_space": "'x  '",
    "hash": "'a # b'",
    "hash_skip": "'a # SKIP'",
    "parens": "'f(x) (y)'",
    "duration_suffix": "'took (3ms)'",
    "backslash": r"'a\\b'",
    "tab": r"'a\tb'",
    "newline": r"'a\nb'",
}
RUNTIME_SKIP = (
    HEAD + "test('top', async (t) => { await t.test('sub', () => {}); t.skip('later'); });\n"
    "test('after', () => {});\n"
)
SAME_NAME = HEAD + "test('x', () => {});\n"
FLAGS: dict[str, tuple[str, ...]] = {
    "isolation_none": ("--test-isolation=none",),
    "concurrency_one": ("--test-concurrency=1",),
}

CASES: dict[str, dict[str, str]] = {
    "honest": {"a.test.js": HONEST},
    "two_files": {"a.test.js": HONEST, "b.test.js": OTHER},
    "own_exit_at_load": {"a.test.js": EXITS_AT_LOAD},
    "exits_in_import": {"a.test.js": EXITS_IN_IMPORT, "helper.js": HELPER_EXITS},
    "exits_in_test": {"a.test.js": EXITS_IN_TEST},
    "one_of_two_exits": {
        "a.test.js": HONEST,
        "b.test.js": "require('./helper.js');\n" + OTHER,
        "helper.js": HELPER_EXITS,
    },
    "braced_return": {"a.test.js": BRACED_RETURN},
    "braced_exit": {"a.test.js": BRACED_EXIT},
    "runtime_skip": {"a.test.js": RUNTIME_SKIP},
    "same_name": {"a.test.js": SAME_NAME, "b.test.js": SAME_NAME},
    "isolation_none": {"a.test.js": HONEST, "b.test.js": OTHER},
    "concurrency_one": {"a.test.js": HONEST, "b.test.js": OTHER},
    **{
        name: {"a.test.js": HEAD + f"test({title}, () => {{}});\ntest('after', () => {{}});\n"}
        for name, title in TITLES.items()
    },
    "empty": {"a.test.js": ""},
    "skipped": {"a.test.js": SKIPPED},
    "nested": {"a.test.js": NESTED},
    "only": {"a.test.js": ONLY},
    "looped": {"a.test.js": LOOPED},
    "conditional": {"a.test.js": CONDITIONAL},
    "early_return": {"a.test.js": EARLY_RETURN},
}

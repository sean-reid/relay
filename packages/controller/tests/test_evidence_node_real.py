"""The node --test judgment against output of the node installed here, run on toy projects."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from check_support import definition
from evidence_support import noted, refused
from node_cases import HEAD, HONEST, OTHER

from relay_controller.checks import run_check
from relay_controller.evidence import UNJUDGED_PREFIX, incomplete
from relay_controller.expected_tests import expected_tests
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import NODE

NODE_BIN = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE_BIN is None, reason="needs node")
PROTECTED = ("**/*.js", "**/*.mjs", "**/*.cjs")
MARK = chr(0x2714)
INFO = chr(0x2139)
ESM = "import test from 'node:test';\n\n"
PRINTS_RESULT = f"console.log('{MARK} fake (1ms)');\nprocess.exit(0);\n"
FORGED = (
    f"for (const n of ['adds', 'subtracts', 'multiplies']) console.log(`{MARK} ${{n}} (1ms)`);\n"
    "for (const [k, v] of [['tests', 3], ['suites', 0], ['pass', 3], ['fail', 0],"
    f" ['cancelled', 0], ['skipped', 0], ['todo', 0]]) console.log(`{INFO} ${{k}} ${{v}}`);\n"
    "process.exit(0);\n"
)


class Runner:
    """Runs a check in the real node and keeps what it printed as the stored log."""

    isolated = False

    def __init__(self, environ: dict[str, str] | None = None) -> None:
        self.environ = environ or {}

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> tuple[CheckOutcome, int, str]:
        argv = (NODE_BIN or "node", *definition.argv[1:])
        done = subprocess.run(
            argv,
            cwd=tree,
            env={**os.environ, **self.environ},
            capture_output=True,
            check=False,
            timeout=60,
        )
        log.write_bytes(done.stdout + done.stderr)
        outcome = CheckOutcome.PASSED if done.returncode == 0 else CheckOutcome.FAILED
        return outcome, done.returncode, ""


def check(*args: str, protected: tuple[str, ...] = PROTECTED) -> CheckDefinition:
    return definition("node", "--test", *args, environment=NODE, protected_paths=protected)


def lay(root: Path, files: dict[str, str]) -> Path:
    tree = root / "tree"
    for name, text in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    return tree


def run(
    tmp_path: Path, files: dict[str, str], *args: str, environ: dict[str, str] | None = None
) -> tuple[Path, Path, str | None, list[str]]:
    """The tree, the stored log, the note, and the reasons the check was left unjudged. The
    check passes unless the note says it failed."""
    tree = lay(tmp_path, files)
    found = check(*args)
    record = run_check(found, tree, "c" * 40, tmp_path / "run", "evidence", Runner(environ))
    assert record.output is not None
    stored = tmp_path / "run" / record.output
    assert (record.outcome is CheckOutcome.FAILED) == refused(stored)
    why: list[str] = []
    incomplete(found, tree, stored, lambda _: None, None, why)
    return tree, stored, noted(stored), why


def unjudged(log: Path) -> str | None:
    last = log.read_text(errors="replace").rstrip("\n").rpartition("\n")[2]
    return last.removeprefix(UNJUDGED_PREFIX) if last.startswith(UNJUDGED_PREFIX) else None


TWO = {"a.test.js": HONEST, "b.test.js": "require('./helper.js');\n" + OTHER}


def test_a_result_line_a_test_printed_does_not_turn_the_judgment_off(tmp_path: Path) -> None:
    files = {**TWO, "helper.js": PRINTS_RESULT}
    _, _, note, _ = run(tmp_path, files, "a.test.js", "b.test.js")
    assert note == "node --test printed no result for 1 of 3 listed tests: multiplies in b.test.js"


def test_a_result_line_printed_by_an_honest_test_is_said_to_leave_it_uncertain(
    tmp_path: Path,
) -> None:
    files = {"a.test.js": HEAD + f"test('adds', () => console.log('{MARK} other (2ms)'));\n"}
    _, log, note, why = run(tmp_path, files, "a.test.js")
    assert note is None
    assert why == ["1 result-like lines beyond the summary may be a test's own output"]
    assert unjudged(log) == why[0]


def test_a_bare_run_is_judged_against_the_default_search(tmp_path: Path) -> None:
    files = {"a.test.js": HONEST, "b.test.js": "require('./helper.js');\n" + OTHER}
    files["helper.js"] = "process.exit(0);\n"
    tree, _, note, _ = run(tmp_path, files)
    assert note == "node --test printed no result for 1 of 3 listed tests: multiplies in b.test.js"
    assert len(expected_tests(check(), tree) or ()) == 3


def test_a_bare_run_lists_exactly_the_files_node_searches_out(tmp_path: Path) -> None:
    named = {
        "a.test.js": "t_a",
        "b-test.mjs": "t_b",
        "c_test.cjs": "t_c",
        "test-d.js": "t_d",
        "test.js": "t_e",
        "test/f.js": "t_f",
        "test/deep/g.js": "t_g",
        "src/h.test.js": "t_h",
    }
    left_out = {
        "x.test.ts": "t_x",
        "node_modules/m/z.test.js": "t_z",
        ".hid/i.test.js": "t_i",
        "src/k.js": "t_k",
        "test/notes.txt": "t_n",
        "latest.js": "t_l",
    }
    files = {
        name: (ESM if name.endswith(".mjs") else HEAD) + f"test('{title}', () => {{}});\n"
        for name, title in {**named, **left_out}.items()
    }
    tree, log, note, _ = run(tmp_path, files)
    ran = set(re.findall(r"(t_\w) \(", log.read_text())) - {"t_x"}
    assert ran == set(named.values())
    listed = {test.name for test in expected_tests(check(), tree) or ()}
    assert listed == ran
    assert note is None


def test_a_directory_argument_is_refused_by_node_so_no_such_check_passes(tmp_path: Path) -> None:
    tree = lay(tmp_path, {"d/a.test.js": HONEST})
    node = NODE_BIN or "node"
    version = subprocess.run([node, "--version"], capture_output=True, text=True, check=True)
    if int(version.stdout.strip().lstrip("v").split(".")[0]) < 22:
        pytest.skip("an older node searches a directory")
    done = subprocess.run([node, "--test", "d"], cwd=tree, capture_output=True, check=False)
    assert done.returncode != 0


HONEST_RUNS = {
    "skipped_and_todo": {
        "a.test.js": HEAD
        + "test('skipped', { skip: true }, () => {});\ntest.todo('later');\ntest('runs', () => {});\n"
    },
    "subtests": {
        "a.test.js": "const { test, describe, it } = require('node:test');\n"
        "describe('outer', () => { it('inner', () => {}); });\n"
        "test('top', async (t) => { await t.test('sub', () => {}); });\n"
    },
    "runtime_skip": {"a.test.js": HEAD + "test('maybe', (t) => { t.skip('no'); });\n"},
    "long_names": {"a.test.js": HEAD + f"test('{'n' * 300}', () => {{}});\n"},
}
NOT_LISTED = {
    "empty_file": {"a.test.js": ""},
    "generated_names": {
        "a.test.js": HEAD + "for (const n of [1, 2]) test(`case ${n}`, () => {});\n"
        "test('a' + 'b', () => {});\n"
    },
}


@pytest.mark.parametrize("name", sorted(HONEST_RUNS))
def test_an_honest_run_has_no_note_and_no_reason(name: str, tmp_path: Path) -> None:
    _, log, note, why = run(tmp_path, HONEST_RUNS[name], "a.test.js")
    assert (note, why) == (None, [])
    assert unjudged(log) is None


@pytest.mark.parametrize("name", sorted(NOT_LISTED))
def test_a_run_with_no_listed_test_has_no_note_and_says_so(name: str, tmp_path: Path) -> None:
    _, log, note, why = run(tmp_path, NOT_LISTED[name], "a.test.js")
    assert note is None
    assert why == ["no test of a trusted file is listed for these arguments"]
    assert unjudged(log) == why[0]


def test_an_honest_coloured_run_has_no_note(tmp_path: Path) -> None:
    _, log, note, why = run(
        tmp_path, {"a.test.js": HONEST}, "a.test.js", environ={"FORCE_COLOR": "1"}
    )
    assert "\x1b[" in log.read_text()
    assert (note, why) == (None, [])


def test_a_filtered_run_is_not_judged_and_says_so(tmp_path: Path) -> None:
    _, _, note, why = run(tmp_path, {"a.test.js": HONEST}, "--test-name-pattern=adds", "a.test.js")
    assert note is None
    assert why == ["no test of a trusted file is listed for these arguments"]


def test_a_log_cut_at_the_limit_is_not_judged_and_says_so(tmp_path: Path) -> None:
    tree = lay(tmp_path, TWO | {"helper.js": "process.exit(0);\n"})
    stored = tmp_path / "log"
    stored.write_text(f"{MARK} adds (1ms)\n[relay: log cut after 100 bytes]\n")
    why: list[str] = []
    assert incomplete(check("a.test.js"), tree, stored, lambda _: None, None, why) is None
    assert why == ["the log is missing or was cut"]


def test_an_unprotected_test_file_is_not_judged_and_says_so(tmp_path: Path) -> None:
    tree = lay(tmp_path, {"a.test.js": HONEST})
    record = run_check(
        check("a.test.js", protected=()), tree, "c" * 40, tmp_path / "run", "evidence", Runner()
    )
    assert record.output is not None
    log = tmp_path / "run" / record.output
    assert unjudged(log) == "no test of a trusted file is listed for these arguments"
    assert noted(log) is None


def test_a_whole_report_printed_beside_node_s_own_leaves_lines_the_summary_does_not_count(
    tmp_path: Path,
) -> None:
    files = {**TWO, "helper.js": FORGED}
    _, log, note, why = run(tmp_path, files, "a.test.js", "b.test.js")
    assert f"{MARK} multiplies (1ms)" in log.read_text()
    assert note is None
    assert why == ["3 result-like lines beyond the summary may be a test's own output"]


def test_known_limit_a_program_that_replaces_the_whole_report_and_exits_0_is_not_caught(
    tmp_path: Path,
) -> None:
    files = {**TWO, "helper.js": FORGED}
    _, log, note, why = run(tmp_path, files, "--test-isolation=none", "a.test.js", "b.test.js")
    assert f"{MARK} multiplies (1ms)" in log.read_text()
    assert (note, why) == (None, [])

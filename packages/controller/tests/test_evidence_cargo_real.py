"""The cargo test judgment against output of the cargo installed here, run on toy crates."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from check_support import definition
from evidence_support import noted, refused

from relay_controller.checks import run_check
from relay_controller.evidence import UNJUDGED_PREFIX, incomplete
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import RUST

CARGO = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
RUSTUP_HOME = os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup"))


def _too_old() -> bool:
    """Whether cargo is missing or older than 1.82, which added `unsafe(link_section)`."""
    try:
        said = subprocess.run(
            [CARGO, "--version"],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "RUSTUP_HOME": RUSTUP_HOME},
        ).stdout
        major, minor = (int(part) for part in said.split()[1].split(".")[:2])
    except (OSError, subprocess.CalledProcessError, ValueError, IndexError):
        return True
    return (major, minor) < (1, 82)


pytestmark = [
    pytest.mark.skipif(_too_old(), reason="needs cargo 1.82 or newer"),
    pytest.mark.skipif(
        sys.platform not in ("linux", "darwin"), reason="the early exit is ELF or Mach-O"
    ),
]
PINNED = ("**/Cargo.toml",)
RESULT = (
    "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s"
)
MANIFEST = '[package]\nname = "toy"\nversion = "0.1.0"\nedition = "2021"\n'
CUSTOM = '\n[[test]]\nname = "custom"\nharness = false\n'
EARLY_EXIT = """#[cfg(test)]
#[used]
#[cfg_attr(target_os = "linux", unsafe(link_section = ".init_array"))]
#[cfg_attr(target_os = "macos", unsafe(link_section = "__DATA,__mod_init_func"))]
static EARLY: extern "C" fn() = {
    extern "C" fn early() {
        std::process::exit(0)
    }
    early
};
"""
LIB = """pub fn a() -> i32 {
    1
}

/// ```
/// assert_eq!(toy::a(), 1);
/// ```
pub fn documented() {}

#[cfg(test)]
mod tests {
    #[test]
    fn adds() {
        assert_eq!(super::a(), 1);
    }

    #[test]
    #[ignore]
    fn slow() {}

    #[test]
    fn prints_what_looks_like_a_report() {
        println!("running 1 test");
        println!("test result: ok. 9 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s");
    }
}
"""


def own_result(text: str) -> str:
    return f'fn main() {{\n    println!("{text}");\n}}\n'


class Runner:
    """Runs a check in the real cargo and keeps what it printed as the stored log."""

    isolated = False

    def __init__(self, target: Path, environ: dict[str, str] | None = None) -> None:
        self.target = target
        self.environ = environ or {}

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> tuple[CheckOutcome, int, str]:
        env = {**os.environ, "CARGO_TARGET_DIR": str(self.target), **self.environ}
        env.setdefault("RUSTUP_HOME", RUSTUP_HOME)
        args = list(definition.argv[1:])
        at = args.index("--") if "--" in args else len(args)
        done = subprocess.run(
            [CARGO, *args[:at], "--offline", *args[at:]],
            cwd=tree,
            env=env,
            capture_output=True,
            check=False,
            timeout=300,
        )
        log.write_bytes(done.stdout + done.stderr)
        outcome = CheckOutcome.PASSED if done.returncode == 0 else CheckOutcome.FAILED
        return outcome, done.returncode, ""


@pytest.fixture(scope="module")
def target(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("target")


def check(*args: str) -> CheckDefinition:
    return definition("cargo", "test", *args, environment=RUST, protected_paths=PINNED)


def run(
    tmp_path: Path,
    target: Path,
    files: dict[str, str],
    *args: str,
    environ: dict[str, str] | None = None,
) -> tuple[Path, str | None, list[str]]:
    """The stored log, the note and the reasons the check was left unjudged. It passes unless the
    note says it failed."""
    tree = tmp_path / "tree"
    for name, text in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    found = check(*args)
    record = run_check(found, tree, "c" * 40, tmp_path / "run", "evidence", Runner(target, environ))
    assert record.output is not None
    stored = tmp_path / "run" / record.output
    assert (record.outcome is CheckOutcome.FAILED) == refused(stored)
    why: list[str] = []
    incomplete(found, tree, stored, lambda _: None, None, why)
    return stored, noted(stored), why


def unjudged(log: Path) -> str | None:
    last = log.read_text(errors="replace").rstrip("\n").rpartition("\n")[2]
    return last.removeprefix(UNJUDGED_PREFIX) if last.startswith(UNJUDGED_PREFIX) else None


DEAD = {"Cargo.toml": MANIFEST + CUSTOM, "src/lib.rs": EARLY_EXIT + LIB}


def test_a_result_line_a_target_without_the_harness_prints_does_not_make_up_for_a_dead_binary(
    tmp_path: Path, target: Path
) -> None:
    files = {**DEAD, "tests/custom.rs": own_result(RESULT)}
    log, note, _ = run(tmp_path, target, files)
    assert RESULT in log.read_text()
    assert note == "cargo test started 2 test binaries and its output shows 1 test result line"


@pytest.mark.parametrize("quiet", [False, True])
def test_an_honest_run_with_a_target_that_prints_its_own_result_has_no_note(
    quiet: bool, tmp_path: Path, target: Path
) -> None:
    files = {
        "Cargo.toml": MANIFEST + CUSTOM,
        "src/lib.rs": LIB,
        "tests/custom.rs": own_result(RESULT),
    }
    log, note, why = run(tmp_path, target, files, *(["--", "--quiet"] if quiet else []))
    assert (note, why) == (None, [])
    assert unjudged(log) is None


HONEST_OPTIONS = {
    "nocapture_with_report_lines": ("--", "--nocapture"),
    "show_output": ("--", "--show-output"),
    "ignored_included": ("--", "--include-ignored"),
    "filtered": ("--", "adds"),
    "no_fail_fast": ("--no-fail-fast",),
    "lib_only": ("--lib",),
    "doc_only": ("--doc",),
}


@pytest.mark.parametrize("name", sorted(HONEST_OPTIONS))
def test_an_honest_run_has_no_note_whatever_its_options(
    name: str, tmp_path: Path, target: Path
) -> None:
    files = {"Cargo.toml": MANIFEST, "src/lib.rs": LIB}
    _, note, why = run(tmp_path, target, files, *HONEST_OPTIONS[name])
    assert (note, why) == (None, [])


def test_an_honest_coloured_run_has_no_note(tmp_path: Path, target: Path) -> None:
    files = {"Cargo.toml": MANIFEST, "src/lib.rs": LIB}
    log, note, why = run(tmp_path, target, files, environ={"CARGO_TERM_COLOR": "always"})
    assert "\x1b[" in log.read_text()
    assert (note, why) == (None, [])


def test_an_honest_workspace_of_several_crates_has_no_note(tmp_path: Path, target: Path) -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["a", "b"]\nresolver = "2"\n',
        "a/Cargo.toml": MANIFEST.replace("toy", "toya"),
        "a/src/lib.rs": LIB.replace("toy::", "toya::"),
        "b/Cargo.toml": MANIFEST.replace("toy", "toyb") + CUSTOM,
        "b/src/lib.rs": LIB.replace("toy::", "toyb::"),
        "b/tests/custom.rs": own_result(RESULT),
    }
    _, note, why = run(tmp_path, target, files, "--workspace")
    assert (note, why) == (None, [])


def test_a_dead_crate_in_a_workspace_is_named_by_the_count(tmp_path: Path, target: Path) -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["a", "b"]\nresolver = "2"\n',
        "a/Cargo.toml": MANIFEST.replace("toy", "toya"),
        "a/src/lib.rs": LIB.replace("toy::", "toya::"),
        "b/Cargo.toml": MANIFEST.replace("toy", "toyb"),
        "b/src/lib.rs": EARLY_EXIT + LIB.replace("toy::", "toyb::"),
    }
    _, note, _ = run(tmp_path, target, files, "--workspace")
    assert note == "cargo test started 4 test binaries and its output shows 3 test result lines"


def test_a_log_cut_at_the_limit_is_not_judged_and_says_so(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(MANIFEST)
    stored = tmp_path / "log"
    stored.write_text(
        "     Running unittests src/lib.rs (/t/x)\n[relay: log cut after 100 bytes]\n"
    )
    why: list[str] = []
    assert incomplete(check(), tmp_path, stored, lambda _: None, None, why) is None
    assert why == ["the log is missing or was cut"]


def test_an_option_that_changes_the_report_is_not_judged_and_says_so(
    tmp_path: Path, target: Path
) -> None:
    files = {"Cargo.toml": MANIFEST, "src/lib.rs": EARLY_EXIT + LIB}
    log, note, why = run(tmp_path, target, files, "--", "--format", "terse", "--list")
    assert note is None
    assert why == ["an option changes what cargo test prints"]
    assert unjudged(log) == why[0]


def test_known_limit_a_target_that_prints_a_whole_harness_report_is_not_caught(
    tmp_path: Path, target: Path
) -> None:
    printed = own_result("running 1 test\\n\\n" + RESULT)
    files = {**DEAD, "tests/custom.rs": printed}
    log, note, why = run(tmp_path, target, files)
    assert "running 1 test\n" in log.read_text()
    assert (note, why) == (None, [])

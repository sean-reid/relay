"""The command with_junit builds, through the real sh with a small program standing in for pytest,
and through the pytest of the dev environment."""

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from check_support import definition

from relay_controller.evidence import incomplete, runs
from relay_controller.evidence_pytest import MARKER, arguments, with_junit
from relay_domain.acceptance import CheckDefinition

FAKE = """#!/bin/sh
for word in "$@"; do
  case "$word" in --junitxml=*) file=${word#--junitxml=} ;; esac
done
case "$MODE" in
  write) echo '<testsuites><testsuite name="x" errors="0" failures="0" skipped="0" tests="1"></testsuite></testsuites>' > "$file" ;;
  none) ;;
  exit3) echo '<testsuites><testsuite name="x" errors="0" failures="0" skipped="0" tests="1"></testsuite></testsuites>' > "$file"; exit 3 ;;
  bare) printf tail; echo '<testsuites><testsuite name="x" errors="0" failures="0" skipped="0" tests="1"></testsuite></testsuites>' > "$file" ;;
  empty) echo '<testsuites/>' > "$file" ;;
  args) printf '%s|' "$@" ;;
esac
"""
ENV = {"PATH": "/usr/bin:/bin"}
TOKEN = "abc123"
TAG = '<testsuite name="x" errors="0" failures="0" skipped="1" tests="1">'.replace(
    'skipped="1"', 'skipped="0"'
)


def run(argv: tuple[str, ...], mode: str) -> tuple[int, str]:
    done = subprocess.run(
        with_junit(argv, TOKEN), capture_output=True, text=True, env={**ENV, "MODE": mode}
    )
    return done.returncode, done.stdout


@pytest.fixture
def fake(tmp_path: Path) -> str:
    program = tmp_path / "pytest"
    program.write_text(FAKE)
    program.chmod(0o755)
    return str(program)


def test_a_written_file_prints_the_marker_and_none_prints_nothing(fake: str) -> None:
    assert run((fake,), "write") == (0, f"\n{MARKER} {TOKEN} {TAG}\n")
    assert run((fake,), "empty") == (0, "\n")
    assert run((fake,), "none") == (0, "\n")


def test_the_status_of_the_program_is_the_status_of_the_run(fake: str) -> None:
    code, out = run((fake,), "exit3")
    assert code == 3
    assert MARKER in out


def test_a_marker_after_output_with_no_newline_is_found_on_its_own_line(fake: str) -> None:
    _, out = run((fake,), "bare")
    assert out.startswith("tail")
    assert out.splitlines()[-1] == f"{MARKER} {TOKEN} {TAG}"


def test_arguments_with_spaces_and_a_leading_dash_reach_the_program_whole(fake: str) -> None:
    _, out = run((fake, "-k", "not slow", "-x y", "--odd arg"), "args")
    assert out.startswith("-k|not slow|-x y|--odd arg|--junitxml=")


@pytest.mark.parametrize(("mode", "noted"), [("write", False), ("none", True)])
def test_the_judgment_follows_the_file_the_stand_in_wrote(
    fake: str, tmp_path: Path, mode: str, noted: bool
) -> None:
    log = tmp_path / "log"
    log.write_text("")

    def again(repeat: CheckDefinition) -> bytes | None:
        done = subprocess.run(repeat.argv, capture_output=True, env={**ENV, "MODE": mode})
        return done.stdout

    assert (incomplete(definition(fake), tmp_path, log, again) is not None) is noted


def real(args: tuple[str, ...], tree: Path) -> tuple[str, str | None]:
    argv = (sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args)
    first = subprocess.run(argv, cwd=tree, capture_output=True, text=True)
    log = tree / "first.log"
    log.write_text(first.stdout)

    def again(repeat: CheckDefinition) -> bytes | None:
        done = subprocess.run(repeat.argv, cwd=tree, capture_output=True)
        return done.stdout if done.returncode == 0 else None

    check = definition(*argv)
    return first.stdout, incomplete(check, tree, log, again)


def tree_with(tmp_path: Path, lib: str) -> Path:
    (tmp_path / "lib.py").write_text(lib)
    (tmp_path / "test_lib.py").write_text("import lib\n\n\ndef test_a():\n    pass\n")
    return tmp_path


def test_an_honest_qq_run_of_the_real_pytest_has_no_note(tmp_path: Path) -> None:
    out, note = real(("-qq",), tree_with(tmp_path, "X = 1\n"))
    assert "passed" not in out
    assert note is None


def test_the_real_pytest_that_exits_at_import_is_noted(tmp_path: Path) -> None:
    out, note = real(("-qq",), tree_with(tmp_path, "import os\nos._exit(0)\n"))
    assert out == ""
    assert note is not None


CERTAIN = [
    (("pytest", "-q"), ("-q",)),
    (("python3", "-m", "pytest"), ()),
    (("uv", "run", "pytest", "-x"), ("-x",)),
    (("uv", "run", "--frozen", "--with", "x", "python", "-m", "pytest"), ()),
    (("uv", "run", "--with", "pytest", "python", "check.py"), None),
    (("python", "tool.py", "-m", "pytest"), None),
    (("uv", "run", "--unknown", "pytest"), None),
    (("uv", "run", "--", "pytest"), None),
    (("python", "-m", "pytest.other"), None),
]


@pytest.mark.parametrize(("argv", "found"), CERTAIN, ids=[" ".join(argv) for argv, _ in CERTAIN])
def test_pytest_is_the_program_only_when_it_is_certain(
    argv: tuple[str, ...], found: tuple[str, ...] | None
) -> None:
    assert arguments(argv) == found
    assert (runs(definition(*argv)) == 2) is (found is not None)


def test_the_tag_is_read_by_the_shell_alone_when_the_image_has_no_grep_or_head(
    fake: str, tmp_path: Path
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("sh", "mktemp", "rm", "cat"):
        found = shutil.which(name, path=ENV["PATH"])
        assert found is not None
        (tools / name).symlink_to(found)
    assert shutil.which("grep", path=str(tools)) is None
    assert shutil.which("head", path=str(tools)) is None
    for mode in ("write", "bare"):
        done = subprocess.run(
            ["/bin/sh", "-c", with_junit((fake,), TOKEN)[2], "sh", TOKEN, fake],
            capture_output=True,
            text=True,
            env={"PATH": str(tools), "MODE": mode},
        )
        assert done.returncode == 0
        assert done.stdout.splitlines()[-1] == f"{MARKER} {TOKEN} {TAG}"


def test_a_file_with_no_trailing_newline_and_the_testsuite_after_other_tags_is_read(
    tmp_path: Path,
) -> None:
    program = tmp_path / "pytest"
    program.write_text(
        '#!/bin/sh\nfor w in "$@"; do case $w in --junitxml=*) f=${w#--junitxml=};; esac; done\n'
        'printf \'<?xml version="1.0"?><testsuites name="a"><testsuite name="x" errors="0" '
        'failures="0" skipped="0" tests="3"><testcase/></testsuite></testsuites>\' > "$f"\n'
    )
    program.chmod(0o755)
    done = subprocess.run(
        with_junit((str(program),), TOKEN), capture_output=True, text=True, env=ENV
    )
    last = done.stdout.splitlines()[-1]
    assert (
        last
        == f'{MARKER} {TOKEN} <testsuite name="x" errors="0" failures="0" skipped="0" tests="3">'
    )


def emitted(tmp_path: Path, content: bytes, path: str = ENV["PATH"]) -> str:
    """The last line the wrapper prints when pytest wrote `content` as its junit file."""
    data = tmp_path / "data.xml"
    data.write_bytes(content)
    program = tmp_path / "emit"
    program.write_text(
        '#!/bin/sh\nfor w in "$@"; do case $w in --junitxml=*) f=${w#--junitxml=};; esac; done\n'
        f'cp "{data}" "$f"\n'
    )
    program.chmod(0o755)
    done = subprocess.run(
        with_junit((str(program),), TOKEN),
        capture_output=True,
        text=True,
        env={"PATH": path},
        timeout=60,
    )
    assert done.returncode == 0
    return done.stdout.splitlines()[-1] if done.stdout.strip() else ""


SUITE = '<testsuite name="{}" errors="0" failures="0" skipped="0" tests="3">'


def test_a_file_with_crlf_line_ends_gives_the_tag_without_a_carriage_return(
    tmp_path: Path,
) -> None:
    xml = (
        b'<?xml version="1.0"?>\r\n<testsuites>\r\n'
        + SUITE.format("x").encode()
        + b"\r\n</testsuites>\r\n"
    )
    assert emitted(tmp_path, xml) == f"{MARKER} {TOKEN} {SUITE.format('x')}"


def test_a_tag_split_across_lines_is_refused(tmp_path: Path) -> None:
    xml = b'<testsuites><testsuite name="x" errors="0"\n failures="0" skipped="0" tests="3">\n</testsuites>'
    assert emitted(tmp_path, xml) == ""
    crlf = xml.replace(b"\n", b"\r\n")
    assert emitted(tmp_path, crlf) == ""


def test_a_backslash_in_the_suite_name_reaches_the_marker_whole(tmp_path: Path) -> None:
    name = r"a\nb\tc%s\\d"
    xml = b"<testsuites>" + SUITE.format(name).encode() + b"</testsuites>"
    assert emitted(tmp_path, xml) == f"{MARKER} {TOKEN} {SUITE.format(name)}"


def test_a_tag_that_never_closes_within_the_prefix_is_refused(tmp_path: Path) -> None:
    xml = b'<testsuites><testsuite name="' + b"a" * 100_000 + b'" errors="0">'
    assert emitted(tmp_path, xml) == ""


@pytest.mark.parametrize("tools", [("dd",), ("head",), ()], ids=["dd", "head", "neither"])
def test_the_tag_is_found_with_dd_or_head_or_neither(
    tmp_path: Path, tools: tuple[str, ...]
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("sh", "mktemp", "rm", "cp", *tools):
        found = shutil.which(name, path=ENV["PATH"])
        assert found is not None
        (bin_dir / name).symlink_to(found)
    xml = b"<testsuites>" + SUITE.format("x").encode() + b"</testsuites>"
    assert emitted(tmp_path, xml, str(bin_dir)) == f"{MARKER} {TOKEN} {SUITE.format('x')}"


def test_a_twenty_megabyte_file_on_one_line_is_read_in_well_under_two_seconds(
    tmp_path: Path,
) -> None:
    xml = b"<testsuites>" + SUITE.format("x").encode() + b"a" * 20_000_000 + b"</testsuites>"
    started = time.monotonic()
    assert emitted(tmp_path, xml) == f"{MARKER} {TOKEN} {SUITE.format('x')}"
    assert time.monotonic() - started < 2

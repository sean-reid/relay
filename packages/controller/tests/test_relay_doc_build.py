import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import relay_doc
from doc_support import Run, write
from doc_support import doc as doc
from doc_support import doc_tree as doc_tree

PANDOC = shutil.which("pandoc")
needs_pandoc = pytest.mark.skipif(PANDOC is None, reason="pandoc is not installed")


def stub(directory: Path, body: str) -> None:
    program = directory / "pandoc"
    program.write_text("#!/bin/sh\n" + body)
    program.chmod(program.stat().st_mode | stat.S_IXUSR)


@needs_pandoc
def test_a_clean_document_converts(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "# Title\n\nText with a [link](https://example.invalid).\n")
    status, out = doc("build", "d.md", "--to", "html")
    assert (status, out.startswith("OK build")) == (0, True)


@needs_pandoc
def test_a_pandoc_warning_fails_the_build(doc: Run, doc_tree: Path) -> None:
    write(doc_tree, "d.md", "# A {#same}\n\n# B {#same}\n")
    status, out = doc("build", "d.md", "--to", "html", "--from", "markdown")
    assert status == 1
    assert out.startswith("FAIL build d.md: pandoc exited 3: [WARNING] Duplicate identifier")


def test_a_missing_file_fails_without_running_pandoc(
    doc: Run, doc_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub(doc_tree.parent, "touch ran\n")
    monkeypatch.setenv("PATH", str(doc_tree.parent))
    assert doc("build", "nope.md", "--to", "html") == (1, "FAIL build nope.md: does not exist\n")
    assert not (doc_tree / "ran").exists()


def test_a_file_outside_the_tree_is_never_handed_to_pandoc(
    doc: Run, doc_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub(tmp_path, "touch ran\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "out.md").write_text("# x\n")
    (doc_tree / "link.md").symlink_to(tmp_path / "out.md")
    for name in ("../out.md", "link.md"):
        status, out = doc("build", name, "--to", "html")
        assert (status, "is outside the tree" in out) == (1, True)
    assert not (doc_tree / "ran").exists()


def test_pandoc_gets_a_fixed_command_line(
    doc: Run, doc_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir, f'echo "$@" > "{tmp_path}/argv"; echo "$HOME" > "{tmp_path}/home"\n')
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    write(doc_tree, "-weird.md", "# T\n")
    status, _ = doc("build", "./-weird.md", "--to", "html")
    assert status == 0
    argv = (tmp_path / "argv").read_text().split()
    assert argv[:6] == ["--sandbox", "--fail-if-warnings", "--from", "gfm", "--to", "html"]
    assert argv[-1] == str((doc_tree / "-weird.md").resolve())
    assert (tmp_path / "home").read_text().strip() != str(Path.home())


def test_a_failing_pandoc_is_one_failure_line(
    doc: Run, doc_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = doc_tree.parent / "bin"
    bin_dir.mkdir()
    stub(bin_dir, 'echo "[WARNING] Could not parse\nsecond line" >&2; exit 3\n')
    monkeypatch.setenv("PATH", str(bin_dir))
    write(doc_tree, "d.md", "# T\n")
    status, out = doc("build", "d.md", "--to", "html")
    assert (status, out) == (1, "FAIL build d.md: pandoc exited 3: [WARNING] Could not parse\n")


def test_a_pandoc_that_hangs_is_killed_and_fails(
    doc: Run, doc_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = doc_tree.parent / "bin"
    bin_dir.mkdir()
    stub(bin_dir, "exec sleep 30\n")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(relay_doc, "PANDOC_SECONDS", 1)
    write(doc_tree, "d.md", "# T\n")
    status, out = doc("build", "d.md", "--to", "html")
    assert (status, "pandoc ran over 1 seconds" in out) == (1, True)


def test_no_pandoc_is_a_broken_environment_not_a_failing_document(
    doc_tree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(doc_tree.parent / "empty"))
    write(doc_tree, "d.md", "# T\n")
    assert relay_doc.main(["build", "d.md", "--to", "html"]) == 2
    seen = capsys.readouterr()
    assert seen.out == ""
    assert "pandoc is not installed" in seen.err


def test_only_html_and_latex_are_accepted(doc: Run) -> None:
    with pytest.raises(SystemExit) as stopped:
        doc("build", "d.md", "--to", "pdf")
    assert stopped.value.code == 2


def test_the_program_runs_as_a_script_and_exits_with_its_status(
    doc_tree: Path,
) -> None:
    from doc_support import PROGRAM

    write(doc_tree, "d.md", "# Guide\n")
    base = ["python3", str(PROGRAM)]
    ok = subprocess.run(
        [*base, "sections", "d.md", "--require", "Guide"], capture_output=True, check=False
    )
    bad = subprocess.run(
        [*base, "sections", "d.md", "--require", "Nope"], capture_output=True, check=False
    )
    use = subprocess.run([*base, "sections"], capture_output=True, check=False)
    assert (ok.returncode, bad.returncode, use.returncode) == (0, 1, 2)

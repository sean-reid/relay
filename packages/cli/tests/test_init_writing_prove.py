"""`relay-controller prove` over a handoff `agentctl init` wrote for a document task.

prove runs command checks on the host, so relay-doc is put on PATH as a launcher for the real
program in images/generic; nothing of the program is replaced.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from test_init import origin as origin
from test_init import run_init
from test_init_writing import CLAIMS, QUEUE, writing_task

from relay_cli.prepare import prepare
from relay_controller.main import main
from repo_fixture import Repo

PROGRAM = Path(__file__).parents[3] / "images" / "generic" / "relay_doc.py"
NAMES = ("sections", "words", "links", "claims", "build")


@pytest.fixture
def handoff(origin: Repo, tmp_path: Path) -> tuple[Path, Repo]:
    origin.write("src/queue.txt", QUEUE)
    origin.write("lib/a.txt", "alpha\n")
    origin.commit("add sources")
    out, result = run_init(tmp_path, origin, tasks=[writing_task(document=CLAIMS)], checks=[])
    assert result.problems == []
    assert prepare(out, origin.root).ready
    return out, origin


def launcher(directory: Path) -> Path:
    directory.mkdir()
    script = directory / "relay-doc"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{PROGRAM}" "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return directory


def prove(out: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, dict[str, Any]]]:
    code = main(["prove", str(out), "--runner", "local", "--json"])
    document = json.loads(capsys.readouterr().out)
    return code, {c["id"]: c for task in document["tasks"] for c in task["checks"]}


def outputs(repo: Repo, argvs: list[list[str]], tmp_path: Path, shim: Path) -> dict[str, str]:
    """What each check's command prints in a copy of the pinned tree."""
    copy = tmp_path / "pinned"
    repo.git("worktree", "add", "--quiet", "--detach", str(copy), "HEAD")
    env = {**os.environ, "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}"}
    found = {}
    for argv in argvs:
        done = subprocess.run(argv, cwd=copy, env=env, capture_output=True, text=True, check=False)
        found[argv[1]] = f"{done.returncode}\n{done.stdout}"
    return found


def test_without_relay_doc_on_the_host_every_check_is_the_wrong_reason(
    handoff: tuple[Path, Repo],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "empty").mkdir()
    git = os.path.dirname(shutil.which("git") or "/usr/bin/git")
    monkeypatch.setenv("PATH", f"{tmp_path / 'empty'}{os.pathsep}{git}")
    assert shutil.which("relay-doc") is None
    code, found = prove(handoff[0], capsys)
    assert code == 1
    assert {c["classification"] for c in found.values()} == {"wrong_reason"}
    assert {c["strength"] for c in found.values()} == {"unproven"}
    assert len(found) == 5


def test_a_document_that_does_not_exist_yet_fails_every_check_for_the_right_reason(
    handoff: tuple[Path, Repo],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    out, repo = handoff
    shim = launcher(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    code, found = prove(out, capsys)
    assert code == 0
    assert {name: found[f"guide-{name}"]["classification"] for name in NAMES} == dict.fromkeys(
        NAMES, "fails"
    )
    assert {found[f"guide-{name}"]["exit_status"] for name in NAMES} == {1}
    assert {found[f"guide-{name}"]["caution"] for name in NAMES} == {None}
    acceptance = json.loads((out / "acceptance.json").read_text())["checks"]
    printed = outputs(repo, [c["argv"] for c in acceptance], tmp_path, shim)
    for name in ("sections", "words", "links", "build"):
        assert printed[name].endswith("does not exist\n"), printed[name]
        assert printed[name].startswith(f"1\nFAIL {name} docs/guide.md: "), printed[name]
    assert printed["claims"].startswith("1\nFAIL claims docs/claims.json: does not exist")


def test_a_stub_document_fails_what_it_lacks_and_guards_what_it_already_has(
    handoff: tuple[Path, Repo],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, repo = handoff
    repo.write("docs/guide.md", "# Guide\n\nTODO\n")
    repo.commit("stub")
    shim = launcher(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    stubbed, result = run_init(
        tmp_path / "again", repo, tasks=[writing_task(document=CLAIMS)], checks=[]
    )
    assert result.problems == []
    assert prepare(stubbed, repo.root).ready
    code, found = prove(stubbed, capsys)
    kinds = {name: found[f"guide-{name}"]["classification"] for name in NAMES}
    pandoc = shutil.which("pandoc") is not None
    assert kinds == {
        "sections": "fails",
        "words": "fails",
        "links": "passes",
        "claims": "fails",
        "build": "passes" if pandoc else "fails",
    }
    assert found["guide-links"]["strength"] == "guard"
    if pandoc:
        assert found["guide-build"]["strength"] == "guard"
        assert code == 0
    else:
        assert found["guide-build"]["exit_status"] == 2
        assert found["guide-build"]["strength"] == "unproven"
        assert code == 1

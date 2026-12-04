"""Each relay-doc subcommand, run on a passing and a failing document in the real sandbox."""

import json
from pathlib import Path

import pytest
from generic_support import generic_box as generic_box
from generic_support import run, tree_of

from relay_controller.container import DockerSandbox

pytestmark = pytest.mark.docker

GOOD = """# Guide

## Install

Run the installer and read the output carefully before you go on to the next step.

## Usage

The queue holds at most sixty-four entries. See [install](#install) and [notes](notes.md).
"""
SOURCE = "The queue holds at most\nsixty-four entries and drops the oldest.\n"


def doc_checks(document: str, claims: str) -> str:
    return f"""
relay-doc sections {document} --require Guide --require Install --require Usage --order
relay-doc words {document} --min 20 --max 200
relay-doc words {document} --section Install --min 5
relay-doc links {document}
relay-doc claims {claims} --document {document} --min-claims 1 --source src
relay-doc build {document} --to html
"""


def run_each(box: DockerSandbox, tree: Path, script: str, tmp_path: Path) -> list[tuple[int, str]]:
    """The exit status and output of each command of `script`, run one after the other."""
    results = []
    for number, command in enumerate(filter(None, script.strip().splitlines())):
        status, log = run(box, tree, command, tmp_path / str(number))
        assert status is not None
        results.append((status, log))
    return results


def test_every_subcommand_passes_a_good_document_in_the_sandbox(
    generic_box: DockerSandbox, tmp_path: Path
) -> None:
    claims = {
        "claims": [
            {
                "passage": "The queue holds at most sixty-four entries.",
                "quote": "queue holds at most sixty-four entries",
                "source": "src/queue.txt",
            }
        ]
    }
    tree = tree_of(
        tmp_path,
        {
            "doc.md": GOOD,
            "notes.md": "# Notes\n",
            "src/queue.txt": SOURCE,
            "claims.json": json.dumps(claims),
        },
    )
    results = run_each(generic_box, tree, doc_checks("doc.md", "claims.json"), tmp_path)
    assert [status for status, _ in results] == [0] * 6, results
    assert all(log.startswith("OK ") or "\nOK " in log for _, log in results)


def test_every_subcommand_fails_a_bad_document_with_a_failure_line(
    generic_box: DockerSandbox, tmp_path: Path
) -> None:
    claims = {"claims": [{"passage": "not there at all", "quote": "x" * 30, "source": "src/q.txt"}]}
    bad = "# Guide\n\n[gone](missing.md) and [bad](#nowhere)\n\n# A {#same}\n\n# B {#same}\n"
    tree = tree_of(
        tmp_path, {"doc.md": bad, "src/q.txt": SOURCE, "claims.json": json.dumps(claims)}
    )
    script = doc_checks("doc.md", "claims.json").replace("--to html", "--to html --from markdown")
    results = run_each(generic_box, tree, script, tmp_path)
    assert [status for status, _ in results] == [1] * 6, results
    for (_, log), name in zip(
        results, ("sections", "words", "words", "links", "claims", "build"), strict=True
    ):
        lines = log.splitlines()
        assert lines
        assert all(line.startswith(f"FAIL {name} ") for line in lines), log


def test_a_missing_document_fails_with_one_line_not_a_usage_error(
    generic_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path, {"README.md": "# Readme\n"})
    status, log = run(generic_box, tree, "relay-doc sections doc.md --require Guide", tmp_path)
    assert (status, log) == (1, "FAIL sections doc.md: does not exist\n")


def test_a_symlink_out_of_the_tree_is_refused_in_the_sandbox(
    generic_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path, {"README.md": "# Readme\n"})
    script = "ln -s /etc/passwd doc.md; relay-doc sections doc.md --require root; s=$?; rm doc.md; exit $s"
    status, log = run(generic_box, tree, script, tmp_path)
    assert "is outside the tree" in log
    assert status == 1

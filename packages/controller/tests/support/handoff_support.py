"""Handoffs made by the real init and prepare over a checkout, for a spec and a held-out tree."""

import shutil
from pathlib import Path
from typing import Any

import yaml

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_controller.prove_handoff import Handoff, load_handoff
from repo_fixture import Repo


def write_spec(directory: Path, spec: dict[str, Any], held_out: Path) -> Path:
    """A spec directory: the brief, the held-out tree as held/, and spec.yaml."""
    directory.mkdir(parents=True)
    (directory / "brief.md").write_text("# Goal\n\nMake the tests pass.\n")
    shutil.copytree(held_out, directory / "held")
    path = directory / "spec.yaml"
    path.write_text(yaml.safe_dump(spec, sort_keys=False))
    return path


def handoff_of(tmp_path: Path, repo: Repo, spec: Path) -> tuple[Path, Handoff]:
    """init a handoff from `spec` over `repo`, prepare it, and load it as prove does."""
    out = tmp_path / "handoff"
    made = initialize(spec, out, repo.root)
    assert made.problems == []
    ready = prepare(out, repo.root)
    assert ready.ready, ready.problems
    return out, load_handoff(out)

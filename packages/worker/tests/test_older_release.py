"""A worker from before the theorem field of a challenge, given a handoff that names one."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from older_release import OldAcceptanceManifest
from pydantic import ValidationError

from relay_worker import loop_main

FIXTURE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "lean-proof" / "acceptance.json"


def readiness(acceptance: Path) -> Any:
    inputs = SimpleNamespace(
        manifest=lambda revision: SimpleNamespace(
            acceptance=SimpleNamespace(checks_manifest="acceptance.json")
        ),
        input_file=lambda revision, path: acceptance,
    )
    gateway = SimpleNamespace(get=lambda: None)
    sandboxes = SimpleNamespace(ready=lambda names: None)
    return loop_main._Readiness(SimpleNamespace(inputs=inputs), gateway, sandboxes)  # type: ignore[arg-type]


def test_the_loops_readiness_step_of_an_older_worker_refuses_the_new_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "theorem" in FIXTURE.read_text()
    monkeypatch.setattr(loop_main, "AcceptanceManifest", OldAcceptanceManifest)
    with pytest.raises(ValidationError, match="theorem"):
        readiness(FIXTURE)(SimpleNamespace(input_revision="r"))


def test_the_same_step_reads_a_handoff_that_names_no_theorem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = json.loads(FIXTURE.read_text())
    for item in data["checks"]:
        item.pop("theorem", None)
    old = tmp_path / "acceptance.json"
    old.write_text(json.dumps(data))
    monkeypatch.setattr(loop_main, "AcceptanceManifest", OldAcceptanceManifest)
    monkeypatch.setattr(loop_main, "names_in", lambda manifest, acceptance: [])
    readiness(old)(SimpleNamespace(input_revision="r"))

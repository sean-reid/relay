import sys
from pathlib import Path
from typing import Any

import pytest
from lean_support import PROOF_FILE, TRUSTED
from prove_support import command, prepared

from relay_controller.main import main
from repo_fixture import Repo

LEAN_NOT_RUN = "4 Lean checks were not executed and their structure is in order; "
REAL_TEST = "the run is their real test"


def closing(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out.rstrip().splitlines()[-1]


def sorry_proof() -> dict[str, str]:
    return {PROOF_FILE: TRUSTED.read_text(encoding="utf-8")}


def test_a_lean_only_handoff_does_not_claim_every_check_fails(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = prepared(repo, "lean-proof", files=sorry_proof())
    assert main(["prove", str(directory), "--runner", "local"]) == 0
    assert closing(capsys) == LEAN_NOT_RUN + REAL_TEST


def test_a_mixed_handoff_names_the_lean_checks_it_did_not_run(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def add_check(checks: dict[str, Any]) -> None:
        checks["checks"].append(command("extra", sys.executable, "-c", "raise SystemExit(1)"))

    def attach(directory: Path) -> None:
        path = directory / "run.yaml"
        path.write_text(path.read_text().replace("[proof-builds,", "[extra, proof-builds,"))

    directory = prepared(
        repo, "lean-proof", acceptance=add_check, files=sorry_proof(), touch=attach
    )
    assert main(["prove", str(directory), "--runner", "local"]) == 0
    assert closing(capsys) == "every other check fails as a check; " + LEAN_NOT_RUN + REAL_TEST


def test_a_handoff_of_failing_checks_still_says_so(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["prove", str(prepared(repo)), "--runner", "local"]) == 0
    assert closing(capsys) == "every check fails as a check"

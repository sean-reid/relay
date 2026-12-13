"""What an opened attempt shows of a Lean check that holds out its statement, and which checks
run again."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from relay_controller.recheck import RecheckError, definition_of
from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckOutcome
from relay_domain.manifest import RunManifest
from relay_domain.opening import opened
from relay_domain.states import AttemptState
from relay_domain.tasks import AttemptRecord, CheckRecord

SLICE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice"
DIGEST = "d" * 64
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def record(check_id: str, adapter: CheckAdapter) -> CheckRecord:
    return CheckRecord(
        check_id=check_id,
        version=1,
        adapter=adapter,
        outcome=CheckOutcome.FAILED,
        commit="a" * 40,
        argv=("lake", "build") if adapter is CheckAdapter.COMMAND else (),
        output=f"checks/{check_id}.log",
        output_sha256=DIGEST,
        input_digest=DIGEST,
        fingerprint=DIGEST,
        detail="the statement does not hold",
    )


def build() -> tuple[RunManifest, AcceptanceManifest, AttemptRecord]:
    run = yaml.safe_load((SLICE / "run.yaml").read_text())
    run["tasks"][0]["acceptance_checks"] = ["lean-held", "lean-build", "unit"]
    manifest = RunManifest.model_validate(run)
    acceptance = AcceptanceManifest.model_validate(
        {
            "schema_version": "1.0",
            "checks": [
                {
                    "id": "lean-held",
                    "adapter": "lean_challenge",
                    "version": 1,
                    "environment": "lean@4.36.0",
                    "timeout_seconds": 600,
                    "held_out": "heldout/statement",
                    "target": "Statement.lean",
                    "target_sha256": DIGEST,
                    "proof_file": "Proof.lean",
                },
                {
                    "id": "lean-build",
                    "adapter": "lean_build",
                    "version": 1,
                    "environment": "lean@4.36.0",
                    "timeout_seconds": 600,
                    "proof_file": "Proof.lean",
                },
                {
                    "id": "unit",
                    "adapter": "command",
                    "version": 1,
                    "environment": "shell@project",
                    "argv": ["true"],
                    "timeout_seconds": 30,
                },
            ],
        }
    )
    attempt = AttemptRecord(
        schema_version="1.0",
        run_id="run-00000001",
        task_id=manifest.tasks[0].id,
        attempt_id=f"{manifest.tasks[0].id}-1",
        number=1,
        input_revision=DIGEST,
        state=AttemptState.REJECTED,
        version=3,
        holder="local",
        fencing_token=1,
        base_commit="1" * 40,
        checks=(
            record("lean-held", CheckAdapter.LEAN_CHALLENGE),
            record("lean-build", CheckAdapter.LEAN_BUILD),
            record("unit", CheckAdapter.COMMAND),
        ),
        updated_at=T0,
    )
    return manifest, acceptance, attempt


def test_a_held_out_lean_check_shows_no_log_command_or_digest() -> None:
    manifest, acceptance, attempt = build()
    seen = {
        item.check_id: item
        for item in opened("run-00000001", manifest, acceptance, attempt, None).attempt.checks
    }
    held = seen["lean-held"]
    assert (held.argv, held.output, held.output_sha256) == ((), None, None)
    assert (held.input_digest, held.fingerprint) == (None, None)
    assert held.detail == "the statement does not hold"
    for name in ("lean-build", "unit"):
        assert seen[name] == next(item for item in attempt.checks if item.check_id == name)


@pytest.mark.parametrize(
    ("check", "said"),
    [
        ("lean-held", "holds out files"),
        ("lean-build", "only command checks run here"),
        ("nope", "has no check nope"),
    ],
)
def test_only_a_command_check_that_holds_nothing_out_runs_again(check: str, said: str) -> None:
    manifest, acceptance, attempt = build()
    view = opened("run-00000001", manifest, acceptance, attempt, None)
    with pytest.raises(RecheckError, match=said):
        definition_of(view, check)
    assert definition_of(view, "unit").id == "unit"

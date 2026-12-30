"""What an opened attempt shows of a Lean check that holds out its statement, and which checks
run again."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from relay_cli.attempt import Opened, summary
from relay_cli.attempt import _keep_logs as keep_logs
from relay_controller.bundling import keep_check_logs
from relay_controller.recheck import RecheckError, definition_of
from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckOutcome
from relay_domain.manifest import RunManifest
from relay_domain.opening import HELD_OUT_DIGEST, OpenedAttempt, opened, unlogged
from relay_domain.states import AttemptState
from relay_domain.tasks import AttemptRecord, CheckRecord
from relay_store.backend import file_backend
from relay_store.errors import NoLogError
from relay_store.opening import attempt_log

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
        input_digest=None if adapter is CheckAdapter.COMMAND else DIGEST,
        fingerprint=DIGEST,
        detail="the statement does not hold",
    )


def build() -> tuple[RunManifest, AcceptanceManifest, AttemptRecord]:
    run = yaml.safe_load((SLICE / "run.yaml").read_text())
    run["tasks"][0]["acceptance_checks"] = [
        "lean-held",
        "lean-build",
        "lean-axioms",
        "lean-recheck",
        "unit",
    ]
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
                    "id": "lean-axioms",
                    "adapter": "lean_axioms",
                    "version": 1,
                    "environment": "lean@4.36.0",
                    "timeout_seconds": 600,
                    "proof_file": "Proof.lean",
                },
                {
                    "id": "lean-recheck",
                    "adapter": "lean_recheck",
                    "version": 1,
                    "environment": "lean@4.36.0",
                    "timeout_seconds": 600,
                    "proof_file": "Proof.lean",
                    "protected_paths": ["Lemmas/**"],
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
            record("lean-axioms", CheckAdapter.LEAN_AXIOMS),
            record("lean-recheck", CheckAdapter.LEAN_RECHECK),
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
    for name in ("lean-axioms", "lean-recheck"):
        assert (seen[name].argv, seen[name].output, seen[name].input_digest) == ((), None, None)
        assert seen[name].fingerprint is None
    kept = {item.check_id: item for item in attempt.checks}
    assert seen["lean-build"] == kept["lean-build"].model_copy(update={"input_digest": None})
    assert seen["unit"] == kept["unit"]
    view = opened("run-00000001", manifest, acceptance, attempt, None)
    assert view.no_logs == ("lean-axioms", "lean-held", "lean-recheck")
    (target,) = [item for item in view.checks if item.id == "lean-held"]
    assert target.target_sha256 == HELD_OUT_DIGEST
    assert view.protected_paths == ("Lemmas/**",)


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


def test_no_log_is_kept_served_or_written_for_a_check_that_shares_a_held_out_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, acceptance, attempt = build()
    view = opened("run-00000001", manifest, acceptance, attempt, None)
    run_id = "11111111-2222-4333-8444-555555555555"
    store = file_backend(tmp_path / "store")
    logs = tmp_path / "run" / "checks"
    logs.mkdir(parents=True)
    for item in attempt.checks:
        (logs / f"{item.check_id}.log").write_text(f"{item.check_id} read the statement\n")
    held = unlogged(acceptance.checks)
    keep_check_logs(
        store.bundles, run_id, attempt.attempt_id, attempt.checks, tmp_path / "run", held
    )
    kept = {
        item.check_id
        for item in attempt.checks
        if store.bundles.fetch_log(run_id, attempt.attempt_id, item.check_id) is not None
    }
    assert kept == {"lean-build", "unit"}

    for item in attempt.checks:
        store.bundles.keep_log(run_id, attempt.attempt_id, item.check_id, b"stored anyway\n")
    monkeypatch.setattr("relay_store.opening.read_attempt", lambda *args: view)
    for name in ("lean-held", "lean-axioms", "lean-recheck"):
        with pytest.raises(NoLogError):
            attempt_log(store.records, store.inputs, store.bundles, run_id, "api", 1, name)
    assert attempt_log(store.records, store.inputs, store.bundles, run_id, "api", 1, "unit")

    asked: list[str] = []

    class Source:
        def log(self, run: str, opened: OpenedAttempt, record: CheckRecord) -> bytes | None:
            asked.append(record.check_id)
            return b"x"

    directory = tmp_path / "checkout"
    directory.mkdir()
    written = keep_logs(Source(), run_id, view, directory)  # type: ignore[arg-type]
    assert sorted(asked) == ["lean-build", "unit"]
    assert sorted(name for name, done in written.items() if done) == ["lean-build", "unit"]
    assert sorted(path.name for path in (directory / ".relay-attempt" / "logs").iterdir()) == [
        "lean-build.log",
        "unit.log",
    ]


def test_a_terminal_escape_in_a_check_detail_is_not_printed(tmp_path: Path) -> None:
    manifest, acceptance, attempt = build()
    noisy = tuple(
        item.model_copy(update={"detail": "\x1b[31mred\x1b[0m"})
        if item.check_id == "unit"
        else item
        for item in attempt.checks
    )
    view = opened(
        "run-00000001", manifest, acceptance, attempt.model_copy(update={"checks": noisy}), None
    )
    printed = "\n".join(summary(Opened(tmp_path, view, "relay/api-1", ())))
    assert "\x1b" not in printed
    assert "[31mred" in printed

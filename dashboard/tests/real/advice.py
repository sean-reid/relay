"""A run submitted with an estimate that agentctl estimate wrote, chances of passing included."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from seed import Seeder

from relay_cli.estimate import Ask, estimate
from relay_cli.prepare import prepare
from relay_domain.advice import AdviceUsage, NoAdvice, PassChanceReply, TierEstimate
from relay_domain.estimate import SpentHistory, SpentRow
from relay_domain.manifest import RunManifest, TaskKind

MODEL = "jev-1.14.0"
CHANCES = {"api": 0.82, "cli": 0.47}
SPENT = ("0.12", "0.18", "0.25", "0.31", "0.40")


def history() -> SpentHistory:
    rows = tuple(
        SpentRow(
            run_id=f"past-{number:08d}",
            task_id="api",
            kind=TaskKind.CODE,
            route_policy="standard-code@1",
            spent_usd=spent,
        )
        for number, spent in enumerate(SPENT)
    )
    return SpentHistory(runs_read=len(rows), items=rows)


def answer(manifest: RunManifest, brief: str) -> PassChanceReply:
    return PassChanceReply(
        wording_version="1",
        asked_at=datetime.now(UTC),
        model=MODEL,
        usage=AdviceUsage(
            input_tokens=510, output_tokens=7, cost_nanos=21_420, latency_seconds=0.8, attempts=1
        ),
        estimates=tuple(
            TierEstimate(task_id=task, policy="standard-code@1", probability=chance)
            for task, chance in CHANCES.items()
        ),
    )


def refusal(manifest: RunManifest, brief: str) -> PassChanceReply:
    return PassChanceReply(
        wording_version="1",
        asked_at=datetime.now(UTC),
        reason=NoAdvice.NOT_LISTED,
        reason_text="not asked: the repository is not on the list",
    )


def written(seeder: Seeder, ask: Ask) -> Callable[[Path], None]:
    def before(directory: Path) -> None:
        with seeder._git():
            prepare(directory, seeder.repo.root)
        done = estimate(directory, history(), datetime.now(UTC).date(), ask)
        assert done.path is not None, done.problems

    return before


def seed(seeder: Seeder) -> dict[str, str]:
    """Two runs through the real estimate writer: one with chances for api and cli, whose guide
    task is documentation and has none, and one whose routing service said nothing."""
    now = datetime.now(UTC)
    asked = seeder.carried(
        "advised", now - timedelta(minutes=20), before_prepare=written(seeder, answer)
    )
    quiet = seeder.carried(
        "unadvised", now - timedelta(minutes=30), before_prepare=written(seeder, refusal)
    )
    return {"advised": asked.run_id, "unadvised": quiet.run_id}

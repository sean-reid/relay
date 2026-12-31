"""Write `attachments/estimate.json` from what finished tasks of past runs cost."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from relay_cli.bundle_read import open_plain
from relay_cli.options import prepare_command
from relay_cli.remote import ApiClient, pass_chances
from relay_cli.remote_commands import refused
from relay_cli.scope import read_handoff
from relay_domain.advice import PassChanceReply
from relay_domain.estimate import (
    ASK_BRIEF_CHARS,
    ESTIMATE_FILE,
    ESTIMATE_MAX_BYTES,
    MIN_HISTORY,
    EstimatedTask,
    EstimateRecord,
    PassSource,
    SpentHistory,
    spread,
    tier_of,
)
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest, TaskKind
from relay_store.attachment import write_attachment

Ask = Callable[[RunManifest, str], PassChanceReply]


@dataclass
class Estimated:
    problems: list[str] = field(default_factory=list)
    notice: str | None = None
    path: Path | None = None
    tasks: tuple[EstimatedTask, ...] = ()


def _history_key(route_policy: str) -> str:
    return tier_of(route_policy).partition("@")[0]


def estimate_tasks(
    manifest: RunManifest, history: SpentHistory, chances: PassChanceReply | None = None
) -> tuple[EstimatedTask, ...]:
    """Each task beside the spend of past tasks of its tier and kind, when there are enough, and
    the chance of an accepted result on the policy it will run under, when one was asked."""
    asked = (
        {(item.task_id, tier_of(item.policy)): item.probability for item in chances.estimates}
        if chances
        else {}
    )
    past: dict[tuple[str, TaskKind], list[Decimal]] = defaultdict(list)
    for row in history.items:
        past[_history_key(row.route_policy), row.kind].append(row.spent_usd)
    found = []
    for task in manifest.tasks:
        tier = tier_of(task.route_policy)
        spent = past[_history_key(task.route_policy), task.kind]
        low = high = None
        if len(spent) >= MIN_HISTORY:
            low, high = (min(each, task.model_budget_usd) for each in spread(spent))
        found.append(
            EstimatedTask(
                id=task.id,
                kind=task.kind,
                tier=tier,
                budget_usd=task.model_budget_usd,
                history=len(spent),
                low_usd=low,
                high_usd=high,
                pass_chance=asked.get((task.id, tier)),
            )
        )
    return tuple(found)


def _brief(directory: Path, manifest: RunManifest) -> str:
    with open_plain(directory, manifest.brief) as file:
        data = file.read(4 * ASK_BRIEF_CHARS)
    return data.decode("utf-8", errors="replace")[:ASK_BRIEF_CHARS]


def estimate(
    directory: Path,
    history: SpentHistory,
    as_of: date,
    ask: Ask | None = None,
    host: str | None = None,
) -> Estimated:
    """Write the estimate for the handoff in `directory`, read as it is now. With `ask`, the chance
    of passing is asked for each task too; when nothing comes back the file says why."""
    result = Estimated()
    manifest, acceptance, acceptance_sha256, result.problems = read_handoff(directory)
    if manifest is None or acceptance is None:
        return result
    chances = None
    if ask is not None:
        try:
            chances = ask(manifest, _brief(directory, manifest))
        except (OSError, ValueError) as error:
            result.problems.append(f"{manifest.brief}: {error}")
            return result
        if chances.reason is not None:
            result.notice = f"no pass chances: {chances.reason_text}"
    result.tasks = estimate_tasks(manifest, history, chances)
    advice = None
    if chances is not None and chances.reason is None:
        advice = PassSource(
            model=chances.model or "",
            wording_version=chances.wording_version,
            asked_at=chances.asked_at,
        )
    record = EstimateRecord(
        schema_version="1.0",
        commit=manifest.source.commit,
        acceptance_sha256=acceptance_sha256,
        manifest_sha256=manifest_hash(manifest),
        min_history=MIN_HISTORY,
        runs_read=history.runs_read,
        as_of=as_of,
        tasks=result.tasks,
        advice=advice,
        advice_note=None if chances is None else chances.reason_text,
        advice_sends=history.advice_sends,
        advice_host=None if history.advice_sends is None else host,
    )
    unsaid = {"advice_sends", "advice_host"} if record.advice_sends is None else None
    data = (record.model_dump_json(indent=2, exclude=unsaid) + "\n").encode()
    if len(data) > ESTIMATE_MAX_BYTES:
        result.problems.append(f"the estimate is {len(data)} bytes, over {ESTIMATE_MAX_BYTES}")
        return result
    result.path = write_attachment(directory, ESTIMATE_FILE, data)
    return result


def next_step(directory: Path) -> str:
    return f"run {prepare_command(directory, None)} again so the bundle lists it"


def asker(client: ApiClient) -> Ask:
    """Asks the API for pass chances, ending the command with a message when it refuses."""

    def ask(manifest: RunManifest, brief: str) -> PassChanceReply:
        with refused():
            return pass_chances(client, manifest, brief)

    return ask

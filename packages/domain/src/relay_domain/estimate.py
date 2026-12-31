"""The estimate `relay estimate` keeps: what comparable past tasks cost, beside each task's budget."""

from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.commandline import relay_command
from relay_domain.events import UtcDatetime
from relay_domain.hashing import manifest_hash
from relay_domain.identifiers import CommitId, Sha256, Slug
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest, TaskKind
from relay_domain.money import Usd, format_usd
from relay_domain.proof import TIERS

MAX_TASKS = 200
ESTIMATE_FILE = "attachments/estimate.json"
ESTIMATE_MAX_BYTES = 128 * 1024
MIN_HISTORY = 5
ASK_RUNS = 25
ASK_BRIEF_CHARS = 24_004
AGAIN = f"run {relay_command('estimate')} and {relay_command('prepare')} again"
NANO = Decimal(1).scaleb(-9)


def spread(spent: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    """The first and third quartile of `spent`, interpolated between neighbours.

    Nothing about fewer than two amounts is a range; callers ask only with `MIN_HISTORY`.
    """
    ordered = sorted(spent)
    last = len(ordered) - 1

    def at(share: Decimal) -> Decimal:
        place = last * share
        below = int(place)
        above = min(below + 1, last)
        found = ordered[below] + (ordered[above] - ordered[below]) * (place - below)
        return found.quantize(NANO, rounding=ROUND_HALF_EVEN)

    return at(Decimal("0.25")), at(Decimal("0.75"))


def tier_of(route_policy: str) -> str:
    """The tier name a route policy goes by, or the policy itself when it has none."""
    return TIERS.get(route_policy, route_policy)


class SpentRow(Contract):
    """What one task of a finished past run cost on one route policy, settled."""

    run_id: str
    task_id: Slug
    kind: TaskKind
    route_policy: str = Field(max_length=300)
    spent_usd: Usd


class SpentHistory(Contract):
    """The reply of the API's spend history: the rows, and how many runs were read for them."""

    runs_read: int = Field(ge=0)
    items: tuple[SpentRow, ...]
    advice_sends: bool | None = None
    """Whether a submit for the repository named in the request sends it to the classification
    service. None when no repository was named."""


class EstimatedTask(Contract):
    id: Slug
    kind: TaskKind
    tier: str = Field(max_length=300)
    budget_usd: Usd
    history: int = Field(ge=0)
    low_usd: Usd | None = None
    high_usd: Usd | None = None
    pass_chance: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def _range(self) -> Self:
        if (self.low_usd is None) != (self.high_usd is None):
            raise ValueError(f"task {self.id}: a range has both ends or neither")
        if self.low_usd is not None and self.high_usd is not None and self.low_usd > self.high_usd:
            raise ValueError(f"task {self.id}: the low end is above the high end")
        return self


class PassSource(Contract):
    """Who gave the pass chances of an estimate, and when."""

    model: str = Field(min_length=1, max_length=200)
    wording_version: str = Field(min_length=1, max_length=100)
    asked_at: UtcDatetime


class EstimateRecord(Contract):
    """`attachments/estimate.json`: the likely cost of each task, from the store as it was read."""

    schema_version: Literal["1.0"]
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    min_history: int = Field(ge=1)
    runs_read: int = Field(ge=0)
    as_of: date
    tasks: tuple[EstimatedTask, ...] = Field(min_length=1, max_length=MAX_TASKS)
    advice: PassSource | None = None
    advice_note: str | None = Field(default=None, max_length=300)
    advice_sends: bool | None = None
    """What the API said a submit of this handoff would do, None when it said nothing."""
    advice_host: str | None = Field(default=None, max_length=253)
    """The host of the API that said it, since another install may answer otherwise."""

    @model_validator(mode="after")
    def _unique(self) -> Self:
        ids = [task.id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("a task is estimated twice")
        if self.advice is None and any(task.pass_chance is not None for task in self.tasks):
            raise ValueError("a pass chance needs the source that gave it")
        if self.advice is not None and self.advice_note is not None:
            raise ValueError("an estimate holds pass chances or the reason for none, and not both")
        return self


def estimate_data(record: EstimateRecord) -> dict[str, Any]:
    """The estimate as the review screen and the API show it: amounts spelled, ranges as strings."""
    return {
        "min_history": record.min_history,
        "runs_read": record.runs_read,
        "as_of": record.as_of.isoformat(),
        "advice": None
        if record.advice is None
        else {
            "model": record.advice.model,
            "wording_version": record.advice.wording_version,
            "asked_at": record.advice.asked_at.isoformat(),
        },
        "advice_note": record.advice_note,
        "tasks": [
            {
                "id": task.id,
                "history": task.history,
                "low_usd": None if task.low_usd is None else format_usd(task.low_usd),
                "high_usd": None if task.high_usd is None else format_usd(task.high_usd),
                "budget_usd": format_usd(task.budget_usd),
                "pass_chance": task.pass_chance,
            }
            for task in record.tasks
        ],
    }


def estimate_problems(data: bytes, manifest: RunManifest, acceptance_sha256: str) -> list[str]:
    """Why an estimate describes some other handoff than `manifest`, or is not an estimate."""
    if len(data) > ESTIMATE_MAX_BYTES:
        return [f"{ESTIMATE_FILE} is over {ESTIMATE_MAX_BYTES} bytes; {AGAIN}"]
    try:
        record = EstimateRecord.model_validate(load_json(data.decode("utf-8")))
    except ValueError as error:
        return [f"{ESTIMATE_FILE}: {explain(error)}; {AGAIN}"]
    problems = [
        f"{ESTIMATE_FILE} describes {what} {theirs}, not {ours}; {AGAIN}"
        for what, theirs, ours in (
            ("commit", record.commit, manifest.source.commit),
            ("acceptance.json sha256", record.acceptance_sha256, acceptance_sha256),
            ("manifest hash", record.manifest_sha256, manifest_hash(manifest)),
        )
        if theirs != ours
    ]
    held = sorted((task.id, task.budget_usd) for task in record.tasks)
    wanted = sorted((task.id, task.model_budget_usd) for task in manifest.tasks)
    if held != wanted:
        problems.append(f"{ESTIMATE_FILE} does not cover the tasks and budgets of the run; {AGAIN}")
    return problems

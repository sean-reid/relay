"""A made-up project's runs for the public screenshots, through the real carry paths."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

import escalation
from seed import CONTROLLER, Seeder

from relay_controller.scripted import Script, Step
from relay_controller.worker import Assignment
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState

REPOSITORY = "example/inventory"
COMMIT = "4be1f07a92c35d6e8a017b3c9d2e5f6081a4c3d7"
PULL_REQUEST = "https://github.com/example/inventory/pull/48"
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
# Dollars per million input and output tokens, from the gateway's price catalog.
PER_MILLION = {"haiku": (Decimal("0.10"), Decimal("0.50")), "sonnet": (2, 10), "opus": (4, 20)}


class Task(NamedTuple):
    id: str
    goal: str
    check: str
    word: str


class Attempt(NamedTuple):
    model: str
    effort: str
    turns: int
    requests: int
    input_tokens: int
    output_tokens: int

    def cost(self) -> Decimal:
        rate_in, rate_out = PER_MILLION[self.model]
        total = self.input_tokens * Decimal(rate_in) + self.output_tokens * Decimal(rate_out)
        return (total / 1_000_000).quantize(Decimal("0.0001"))

    def usage(self) -> tuple[int, int, int, int]:
        return self.turns, self.requests, self.input_tokens, self.output_tokens


SCAN = (
    Task(
        "decode-scanned-codes",
        "Decode EAN-13 and Code 128 barcodes from scanner input.",
        "decodes-ean-13",
        "EAN-13",
    ),
    Task(
        "find-item-by-barcode",
        "Find the item for a decoded barcode and return its stock.",
        "finds-item-by-barcode",
        "barcode",
    ),
    Task(
        "receiving-desk-notes",
        "Describe the scanner settings for the receiving desk.",
        "notes-cover-scanner",
        "scanner",
    ),
)
ALERTS = (
    Task(
        "reorder-point-field",
        "Add a reorder point to every item.",
        "items-have-reorder-point",
        "reorder point",
    ),
    Task(
        "alert-on-low-stock",
        "Alert managers when an item's stock reaches its reorder point.",
        "alert-fires-at-reorder-point",
        "alert",
    ),
    Task(
        "alert-settings-notes",
        "Explain how managers turn alerts on and off.",
        "notes-cover-alert-settings",
        "alerts",
    ),
)
DUPLICATES = (
    Task(
        "match-on-supplier-code",
        "Match imported rows to items by supplier code.",
        "match-uses-supplier-code",
        "supplier code",
    ),
    Task(
        "merge-duplicates",
        "Merge rows that match the same item, keeping the larger stock count.",
        "merge-keeps-larger-stock",
        "merge",
    ),
    Task(
        "import-notes",
        "Describe how the import treats duplicate rows.",
        "notes-cover-merging",
        "duplicate",
    ),
)
LEAD_TIMES = (
    Task(
        "compute-lead-times",
        "Compute each supplier's average days from order to delivery.",
        "lead-time-is-an-average",
        "average",
    ),
    Task(
        "flag-late-suppliers",
        "List suppliers whose average lead time passed ten days.",
        "late-suppliers-are-listed",
        "late",
    ),
    Task(
        "lead-time-notes",
        "Explain the lead-time report for purchasing.",
        "notes-cover-lead-times",
        "lead time",
    ),
)
CSV = (
    Task(
        "stock-level-query",
        "Read every item's stock level for one warehouse.",
        "query-names-warehouse",
        "warehouse",
    ),
    Task(
        "write-csv-file",
        "Write the stock levels to a CSV file with a header row.",
        "csv-has-header",
        "header",
    ),
    Task(
        "export-notes",
        "Document the export command and its columns.",
        "notes-cover-export",
        "export",
    ),
)
PAGING = (
    Task(
        "page-cursor-query",
        "Return items a page at a time with a cursor.",
        "query-returns-cursor",
        "cursor",
    ),
    Task(
        "page-links",
        "Add next and previous links to each page of items.",
        "pages-link-both-ways",
        "next",
    ),
    Task(
        "paging-notes",
        "Describe how clients walk through the pages.",
        "notes-cover-paging",
        "pages",
    ),
)
ALERT = AskedQuestion(
    kind=QuestionKind.SCOPE,
    text="Should an alert fire when stock reaches the reorder point, or only once it drops below?",
    choices=("At the reorder point", "Below the reorder point"),
)


def _paths(tasks: tuple[Task, ...]) -> tuple[str, str, str]:
    return (f"src/{tasks[0].id}.txt", f"cli/{tasks[1].id}.txt", f"docs/{tasks[2].id}.md")


def _good(tasks: tuple[Task, ...]) -> dict[str, tuple[Step, ...]]:
    return {
        task.id: (Step(write={path: f"{task.goal}\n{task.word}\n"}, summary=task.goal),)
        for task, path in zip(tasks, _paths(tasks), strict=True)
    }


def _manifest(tasks: tuple[Task, ...]) -> Callable[[dict[str, Any]], None]:
    def edit(manifest: dict[str, Any]) -> None:
        manifest["source"] = {"repository": REPOSITORY, "commit": COMMIT, "target_branch": "main"}
        kinds = (("code", "standard-code@1"),) * 2 + (("documentation", "grounded-writing@1"),)
        manifest["tasks"] = [
            {
                "id": task.id,
                "kind": kind,
                "environment": "shell@project",
                "goal": task.goal,
                "writable_paths": [path.split("/")[0] + "/**"],
                "model_budget_usd": "1.00",
                "route_policy": route,
                "acceptance_checks": [task.check],
                **({"depends_on": [tasks[0].id, tasks[1].id]} if kind == "documentation" else {}),
            }
            for task, path, (kind, route) in zip(tasks, _paths(tasks), kinds, strict=True)
        ]

    return edit


def _checks(tasks: tuple[Task, ...]) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "checks": [
            {
                "id": task.check,
                "adapter": "command",
                "version": 1,
                "environment": "shell@project",
                "argv": ["grep", "-q", task.word, path],
                "timeout_seconds": 30,
            }
            for task, path in zip(tasks, _paths(tasks), strict=True)
        ],
    }


def _spend(seeder: Seeder, run_id: str, tasks: tuple[Task, ...], rows: tuple[Attempt, ...]) -> None:
    for task, row in zip(tasks, rows, strict=False):
        seeder.evidence(
            run_id,
            task.id,
            f"{task.id}-1",
            str(row.cost()),
            row.model,
            effort=row.effort,
            usage=row.usage(),
        )


def _opened(seeder: Seeder, run_id: str, at: datetime) -> None:
    seeder.backend.records.advance(
        seeder.backend.records.run(run_id),
        RunState.COMPLETED_WITH_PR,
        actor=CONTROLLER,
        at=at,
        rationale="the pull request was opened",
        evidence=(PULL_REQUEST,),
    )
    seeder.summarise(run_id)


def _escalated_usage(tasks: tuple[Task, ...]) -> Callable[[Assignment], escalation.Usage]:
    rows = {
        (tasks[0].id, 0): Attempt("sonnet", "medium", 8, 7, 196_400, 9_900),
        (tasks[0].id, 1): Attempt("opus", "high", 11, 9, 318_700, 21_400),
        (tasks[1].id, 0): Attempt("sonnet", "medium", 6, 5, 139_800, 8_600),
        (tasks[2].id, 0): Attempt("sonnet", "medium", 4, 4, 97_300, 6_900),
    }

    def usage(assignment: Assignment) -> escalation.Usage:
        row = rows[assignment.task.id, assignment.rung]
        return escalation.Usage(
            row.turns, row.requests, row.input_tokens, row.output_tokens, row.cost()
        )

    return usage


def seed(seeder: Seeder) -> dict[str, str]:
    """The checkout names the sample repository while the runs are made, then goes back."""
    seeder.repo.git("remote", "set-url", "origin", f"git@github.com:{REPOSITORY}.git")
    try:
        return _runs(seeder)
    finally:
        seeder.repo.git("remote", "set-url", "origin", "git@github.com:OWNER/REPO.git")


def _runs(seeder: Seeder) -> dict[str, str]:
    """Six runs of one project: working, waiting on a question, escalated, ready to publish, and
    two with their pull requests open."""
    now = datetime.now(UTC)
    ids: dict[str, str] = {}

    steps = _good(SCAN)
    steps[SCAN[1].id] = (Step(crash=True),)
    running = seeder.carried(
        "receiving-barcode-scan",
        now - 20 * MINUTE,
        Script(tasks=steps),
        edit=_manifest(SCAN),
        acceptance=_checks(SCAN),
        enduring=True,
    )
    assert running.state is RunState.RUNNING, running.state
    _spend(seeder, running.run_id, SCAN, (Attempt("sonnet", "medium", 7, 6, 184_300, 9_450),))
    ids["running"] = running.run_id

    steps = _good(ALERTS)
    blocked = Step(
        status=ResultStatus.BLOCKED, summary="the reorder rule is ambiguous", questions=(ALERT,)
    )
    steps[ALERTS[1].id] = (blocked, *steps[ALERTS[1].id])
    asking = seeder.carried(
        "low-stock-alerts",
        now - 50 * MINUTE,
        Script(tasks=steps),
        edit=_manifest(ALERTS),
        acceptance=_checks(ALERTS),
    )
    assert asking.state is RunState.NEEDS_INPUT, asking.state
    _spend(
        seeder,
        asking.run_id,
        ALERTS,
        (
            Attempt("haiku", "low", 4, 4, 96_200, 5_100),
            Attempt("sonnet", "medium", 6, 5, 142_800, 7_300),
        ),
    )
    ids["asking"] = asking.run_id

    steps = _good(DUPLICATES)
    first = DUPLICATES[0].id
    wrong = Step(write={_paths(DUPLICATES)[0]: "nothing useful\n"})
    steps[first] = (wrong, *steps[first])
    block, titled = escalation.block("4.00", "8.00"), _manifest(DUPLICATES)

    def edit(manifest: dict[str, Any]) -> None:
        titled(manifest)
        block(manifest)

    escalated = seeder.carried(
        "supplier-import-duplicates",
        now - 3 * HOUR,
        Script(tasks=steps),
        edit=edit,
        acceptance=_checks(DUPLICATES),
        worker=escalation.workers(seeder, Script(tasks=steps), _escalated_usage(DUPLICATES)),
    )
    ids["escalated"] = escalated.run_id
    _opened(seeder, escalated.run_id, now - 2 * HOUR)

    finished = (
        (
            "ready",
            "supplier-lead-times",
            LEAD_TIMES,
            5 * HOUR,
            (
                Attempt("sonnet", "medium", 9, 8, 236_500, 12_800),
                Attempt("haiku", "low", 5, 5, 118_400, 6_900),
                Attempt("sonnet", "medium", 4, 4, 88_700, 6_200),
            ),
        ),
        (
            "csv",
            "stock-level-csv-export",
            CSV,
            27 * HOUR,
            (
                Attempt("sonnet", "medium", 6, 5, 151_200, 8_100),
                Attempt("haiku", "low", 3, 3, 64_900, 3_700),
                Attempt("sonnet", "medium", 5, 4, 102_300, 7_400),
            ),
        ),
        (
            "paging",
            "item-list-paging",
            PAGING,
            52 * HOUR,
            (
                Attempt("sonnet", "medium", 8, 7, 207_600, 10_900),
                Attempt("sonnet", "medium", 5, 5, 133_100, 7_800),
                Attempt("haiku", "low", 4, 4, 91_500, 5_600),
            ),
        ),
    )
    for name, title, tasks, age, rows in finished:
        run = seeder.carried(
            title,
            now - age,
            Script(tasks=_good(tasks)),
            edit=_manifest(tasks),
            acceptance=_checks(tasks),
        )
        _spend(seeder, run.run_id, tasks, rows)
        if name != "ready":
            _opened(seeder, run.run_id, now - age + 40 * MINUTE)
        ids[name] = run.run_id
    return ids

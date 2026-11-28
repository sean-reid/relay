"""The report and run detail, built the way the CLI builds them for the file store."""

from collections.abc import Iterable
from typing import Any

from relay_api.deps import Services
from relay_domain.publishing import PublishRequest
from relay_store import report


def build_report(stores: Services, run_id: str) -> dict[str, Any]:
    """The single place the API reads evidence for a report; it takes what `build` takes."""
    return report.build(stores.records, stores.inputs, stores.evidence, run_id)


def render_report(data: dict[str, Any]) -> str:
    return report.render(data)


def damaged_list(found: Iterable[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"run_id": run_id, "question_id": question_id} for run_id, question_id in found]


def run_questions(stores: Services, run_id: str) -> dict[str, Any]:
    """The run's questions, answered ones too, and those that could not be read."""
    return {
        "items": [q.model_dump(mode="json") for q in stores.records.questions(run_id)],
        "damaged": damaged_list(
            (run_id, question_id) for question_id in stores.records.damaged_questions(run_id)
        ),
    }


def detail(
    data: dict[str, Any], request: PublishRequest | None, asked: dict[str, Any]
) -> dict[str, Any]:
    """Run detail: the report's parts, the publish request, and the run's questions."""
    found = {key: data[key] for key in ("run", "tasks", "candidate", "pull_request")}
    return {
        **found,
        "publish_request": None if request is None else request.model_dump(mode="json"),
        "questions": asked["items"],
        "damaged": asked["damaged"],
    }

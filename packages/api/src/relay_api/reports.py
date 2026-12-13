"""The report and run detail, built the way the CLI builds them for the file store."""

from collections.abc import Iterable
from typing import Any

from relay_api.deps import Services
from relay_domain.control import RunControl, pending
from relay_domain.publishing import PublishRequest
from relay_domain.states import RunState
from relay_store import report
from relay_store.errors import DamagedControlError


def build_report(stores: Services, run_id: str, *, brief: bool = False) -> dict[str, Any]:
    """The single place the API reads evidence for a report; it takes what `build` takes."""
    return report.build(
        stores.records, stores.inputs, stores.evidence, run_id, stores.digested, brief=brief
    )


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


def held_control(stores: Services, run_id: str) -> tuple[RunControl | None, bool]:
    """The run's control, and whether it is stored in a form that cannot be read."""
    try:
        return stores.control.control(run_id), False
    except DamagedControlError:
        return None, True


def control_view(control: RunControl, state: RunState) -> dict[str, Any]:
    """The stored control and whether the controller still has to move the run to carry it out."""
    return {**control.model_dump(mode="json"), "pending": pending(control, state)}


def detail(
    data: dict[str, Any],
    request: PublishRequest | None,
    asked: dict[str, Any],
    control: RunControl | None,
    control_damaged: bool,
    estimate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run detail: the report's parts, the publish request, the control, and the questions.

    The escalation settings and pool are there only when the manifest has the block, and `estimate`
    only when the deployment shows pass chances and the run was submitted with one.

    A control that cannot be read is null and flagged in `control_damaged`; `damaged` names
    questions only.
    """
    found = {key: data[key] for key in ("run", "tasks", "candidate", "pull_request")}
    return {
        **found,
        **({"escalation": data["escalation"]} if "escalation" in data else {}),
        **({} if estimate is None else {"estimate": estimate}),
        "publish_request": None if request is None else request.model_dump(mode="json"),
        "control": None
        if control is None
        else control_view(control, RunState(data["run"]["state"])),
        "control_damaged": control_damaged,
        "questions": asked["items"],
        "damaged": asked["damaged"],
    }

"""The report and run detail, built the way the CLI builds them for the file store."""

from typing import Any

from relay_api.deps import Services
from relay_domain.publishing import PublishRequest
from relay_store import report


def build_report(stores: Services, run_id: str) -> dict[str, Any]:
    """The single place the API reads evidence for a report; it takes what `build` takes."""
    return report.build(stores.records, stores.inputs, stores.evidence, run_id)


def render_report(data: dict[str, Any]) -> str:
    return report.render(data)


def detail(data: dict[str, Any], request: PublishRequest | None) -> dict[str, Any]:
    found = {key: data[key] for key in ("run", "tasks", "candidate", "pull_request")}
    return {
        **found,
        "publish_request": None if request is None else request.model_dump(mode="json"),
    }

"""What a saved OpenTofu plan would do, read from its JSON."""

from dataclasses import dataclass, field
from typing import Any

from relay_cloud.errors import CloudError

SAFE = {"create", "update"}
PACKAGE_LOCATION = ("filename", "source_code_hash", "s3_bucket", "s3_key", "s3_object_version")
API_FUNCTION = "aws_lambda_function.api"


@dataclass(frozen=True)
class Plan:
    changes: dict[str, tuple[str, ...]]
    types: dict[str, str]
    values: dict[str, dict[str, Any]] = field(default_factory=dict)
    changed: dict[str, list[str]] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.changes

    def of(self, action: str) -> list[str]:
        return sorted(a for a, actions in self.changes.items() if actions == (action,))

    def emails(self) -> list[str]:
        """The email subscriptions the plan creates, which each wait for the owner to confirm."""
        return [
            a
            for a in self.of("create")
            if self.types[a] == "aws_sns_topic_subscription"
            and self.values.get(a, {}).get("protocol") == "email"
        ]

    @property
    def unsafe(self) -> list[str]:
        return sorted(a for a, actions in self.changes.items() if not set(actions) <= SAFE)


def summarize(shown: dict[str, Any]) -> Plan:
    changes: dict[str, tuple[str, ...]] = {}
    types: dict[str, str] = {}
    values: dict[str, dict[str, Any]] = {}
    changed: dict[str, list[str]] = {}
    for item in shown.get("resource_changes", []):
        address = item["address"]
        if item["change"].get("importing") or item.get("previous_address"):
            raise CloudError(
                f"The plan imports or moves {address}, which I never do. I changed nothing. "
                "Look at the plan with tofu by hand before going on."
            )
        actions = tuple(item["change"]["actions"])
        if item.get("mode", "managed") != "managed" or actions in (("no-op",), ("read",)):
            continue
        changes[address] = actions
        types[address] = item["type"]
        if actions in (("update",), ("create",)):
            after = item["change"].get("after") or {}
            values[address] = {k: v for k, v in after.items() if k not in PACKAGE_LOCATION}
        if actions == ("update",):
            before = item["change"].get("before") or {}
            after = item["change"].get("after") or {}
            changed[address] = sorted(
                k
                for k in set(before) | set(after)
                if k not in PACKAGE_LOCATION and before.get(k) != after.get(k)
            )
    return Plan(changes, types, values, changed)


def refuse_removals(plan: Plan) -> None:
    if plan.unsafe:
        shown = ", ".join(plan.unsafe[:5]) + (", ..." if len(plan.unsafe) > 5 else "")
        raise CloudError(
            f"The plan would delete or replace {len(plan.unsafe)} resource(s): {shown}. "
            "I never do that. I changed nothing. Look at the plan with tofu by hand "
            "before going on."
        )


def refuse_unpublished(plan: Plan) -> None:
    """A change to the API function's settings reaches the live alias only after a republish."""
    if API_FUNCTION in plan.of("update"):
        raise CloudError(
            "That change updates the API function's settings, and the API serves them only after "
            "a new version is published, which I don't do yet. I changed nothing. To make it, "
            "apply it with tofu yourself and then run: uv run python scripts/deploy_api.py "
            "--republish --function NAME --check-url API_URL/health"
        )


def differences(preview: Plan, real: Plan) -> list[str]:
    lines = []
    for address in sorted(set(preview.changes) | set(real.changes)):
        before, after = preview.changes.get(address), real.changes.get(address)
        if before != after:
            lines.append(f"{address}: previewed {before or 'nothing'}, now {after or 'nothing'}")
        elif preview.values.get(address) != real.values.get(address):
            lines.append(f"{address}: the values it would set differ from the preview")
    return lines


def _after_a_clear(error: CloudError, cleared: list[str]) -> CloudError:
    """A refusal that comes after the half-made marks were cleared must not say nothing changed."""
    said = str(error).replace(" I changed nothing.", "")
    return CloudError(
        f"{said} I had already cleared the half-made mark on {', '.join(cleared)} in the state. "
        "That changes nothing in AWS, and the next run plans it as a resource that is there."
    )


def require_same(preview: Plan, real: Plan, *, cleared: list[str] | None = None) -> None:
    try:
        _require_same(preview, real)
    except CloudError as error:
        if not cleared:
            raise
        raise _after_a_clear(error, cleared) from None


def _require_same(preview: Plan, real: Plan) -> None:
    refuse_removals(real)
    lines = differences(preview, real)
    if lines:
        raise CloudError(
            "The plan I'm about to apply is not the one you said yes to, so I stopped before "
            "applying it:\n  " + "\n  ".join(lines[:8]) + "\nRun me again to see the new plan."
        )

"""What a saved OpenTofu plan would do, read from its JSON."""

from dataclasses import dataclass
from typing import Any

from relay_cloud.errors import CloudError

SAFE = {"create", "update"}


@dataclass(frozen=True)
class Plan:
    changes: dict[str, tuple[str, ...]]
    types: dict[str, str]

    @property
    def empty(self) -> bool:
        return not self.changes

    def of(self, action: str) -> list[str]:
        return sorted(a for a, actions in self.changes.items() if actions == (action,))

    @property
    def unsafe(self) -> list[str]:
        return sorted(a for a, actions in self.changes.items() if not set(actions) <= SAFE)


def summarize(shown: dict[str, Any]) -> Plan:
    changes: dict[str, tuple[str, ...]] = {}
    types: dict[str, str] = {}
    for item in shown.get("resource_changes", []):
        actions = tuple(item["change"]["actions"])
        if item.get("mode", "managed") != "managed" or actions in (("no-op",), ("read",)):
            continue
        changes[item["address"]] = actions
        types[item["address"]] = item["type"]
    return Plan(changes, types)


def refuse_removals(plan: Plan) -> None:
    if plan.unsafe:
        shown = ", ".join(plan.unsafe[:5]) + (", ..." if len(plan.unsafe) > 5 else "")
        raise CloudError(
            f"The plan would delete or replace {len(plan.unsafe)} resource(s): {shown}. "
            "I never do that. I changed nothing. Look at the plan with tofu by hand "
            "before going on."
        )


def differences(preview: Plan, real: Plan) -> list[str]:
    lines = []
    for address in sorted(set(preview.changes) | set(real.changes)):
        before, after = preview.changes.get(address), real.changes.get(address)
        if before != after:
            lines.append(f"{address}: previewed {before or 'nothing'}, now {after or 'nothing'}")
    return lines


def require_same(preview: Plan, real: Plan) -> None:
    refuse_removals(real)
    lines = differences(preview, real)
    if lines:
        raise CloudError(
            "The plan I'm about to apply is not the one you said yes to, so I stopped before "
            "applying it:\n  " + "\n  ".join(lines[:8]) + "\nRun me again to see the new plan."
        )

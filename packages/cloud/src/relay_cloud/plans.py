"""What a saved OpenTofu plan would do, read from its JSON.

Addresses are shown without the `module.relay.` that infra/platform puts them under, unless the
bare address is in the plan too. The move of a resource into that module is the one move a plan
may hold, with the two bucket lifecycle rules that were one resource before they were two."""

from dataclasses import dataclass, field
from typing import Any

from relay_cloud.errors import CloudError

SAFE = {"create", "update"}
PACKAGE_LOCATION = ("filename", "source_code_hash", "s3_bucket", "s3_key", "s3_object_version")
API_FUNCTION = "aws_lambda_function.api"
REPUBLISHED = frozenset({"environment"})
COMPUTED = ("qualified_arn", "qualified_invoke_arn", "version")
MODULE = "module.relay."
LIFECYCLE = "aws_s3_bucket_lifecycle_configuration"
OLD_LIFECYCLE = {
    f'{LIFECYCLE}.inputs_reports["{key}"]': f"{MODULE}{LIFECYCLE}.{key}"
    for key in ("inputs", "reports")
}


@dataclass(frozen=True)
class Plan:
    changes: dict[str, tuple[str, ...]]
    types: dict[str, str]
    values: dict[str, dict[str, Any]] = field(default_factory=dict)
    changed: dict[str, list[str]] = field(default_factory=dict)
    moved: int = 0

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
        return self.unsafe_except(frozenset())

    def unsafe_except(self, replaceable: frozenset[str]) -> list[str]:
        """The addresses that are deleted or replaced, apart from resources of the given types."""
        return sorted(
            a
            for a, actions in self.changes.items()
            if not set(actions) <= SAFE and self.types.get(a) not in replaceable
        )


def moves_text(count: int) -> str:
    noun = "resource" if count == 1 else "resources"
    return (
        f"{count} {noun} move to the layout of relay's infra files in the state, "
        "which changes nothing in AWS. An older checkout of relay can't be used with this "
        "install after it."
    )


def moves_line(count: int) -> str:
    return f"Addresses: {moves_text(count)}"


def bare(address: str) -> str:
    """An address as plans show it, without the module that infra/platform puts it under."""
    return address.removeprefix(MODULE)


def _known_move(previous: str, address: str) -> bool:
    return address == MODULE + previous or OLD_LIFECYCLE.get(previous) == address


def summarize(shown: dict[str, Any]) -> Plan:
    changes: dict[str, tuple[str, ...]] = {}
    types: dict[str, str] = {}
    values: dict[str, dict[str, Any]] = {}
    changed: dict[str, list[str]] = {}
    moved = 0
    present = {item["address"] for item in shown.get("resource_changes", [])}
    for item in shown.get("resource_changes", []):
        address = item["address"]
        previous = item.get("previous_address")
        if item["change"].get("importing") or (previous and not _known_move(previous, address)):
            raise CloudError(
                f"The plan imports or moves {address}, which I never do. I changed nothing. "
                "Look at the plan with tofu by hand before going on."
            )
        moved += bool(previous)
        if address.startswith(MODULE) and address.removeprefix(MODULE) not in present:
            address = address.removeprefix(MODULE)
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
                if k not in PACKAGE_LOCATION + COMPUTED and before.get(k) != after.get(k)
            )
    return Plan(changes, types, values, changed, moved)


def refuse_removals(plan: Plan, replaceable: frozenset[str] = frozenset()) -> None:
    unsafe = plan.unsafe_except(replaceable)
    if unsafe:
        shown = ", ".join(unsafe[:5]) + (", ..." if len(unsafe) > 5 else "")
        raise CloudError(
            f"The plan would delete or replace {len(unsafe)} resource(s): {shown}. "
            "I never do that. I changed nothing. Look at the plan with tofu by hand "
            "before going on."
        )


def goes_live_by_republish(plan: Plan) -> bool:
    """A change to the API function's environment reaches the live alias only through a
    republish, which `up` does after the apply."""
    return API_FUNCTION in plan.of("update")


def refuse_unpublished(plan: Plan) -> None:
    """The API function may change only in its environment. Any other change needs a deploy of
    its own, which `up` does not do."""
    other = [k for k in plan.changed.get(API_FUNCTION, []) if k not in REPUBLISHED]
    if other:
        raise CloudError(
            f"That change updates the API function's {', '.join(other)}, which the API serves "
            "only after a new version is published, and I publish only a changed environment. "
            "I changed nothing. To make it, apply it with tofu yourself and then run: uv run "
            "python scripts/deploy_api.py --republish --function NAME --check-url API_URL/health"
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


def require_same(
    preview: Plan,
    real: Plan,
    *,
    cleared: list[str] | None = None,
    replaceable: frozenset[str] = frozenset(),
) -> None:
    try:
        _require_same(preview, real, replaceable)
    except CloudError as error:
        if not cleared:
            raise
        raise _after_a_clear(error, cleared) from None


def _require_same(preview: Plan, real: Plan, replaceable: frozenset[str]) -> None:
    refuse_removals(real, replaceable)
    lines = differences(preview, real)
    if lines:
        raise CloudError(
            "The plan I'm about to apply is not the one you said yes to, so I stopped before "
            "applying it:\n  " + "\n  ".join(lines[:8]) + "\nRun me again to see the new plan."
        )

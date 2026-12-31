"""Reading an OpenTofu state for what an interrupted create leaves in it.

When OpenTofu is stopped or fails in the middle of creating a resource that already has an id,
the resource is saved as tainted, and the next plan replaces it. This command never deletes, so
it finishes such a resource in place instead: the plan is made on a copy of the state with the
mark removed, and after the owner's yes `tofu untaint` removes it from the real state.
"""

import json
from typing import Any

from relay_cloud import plans
from relay_cloud.advice import DEFAULT_DAILY_LIMIT, Scope
from relay_cloud.errors import CloudError
from relay_cloud.settings import DEFAULT_HOURLY_LIMIT


def _parse(text: str) -> list[dict[str, Any]]:
    try:
        resources = json.loads(text)["resources"]
        if not isinstance(resources, list):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        raise CloudError(
            "An OpenTofu state I hold is not something I can read. I changed nothing. "
            "Look at it with tofu by hand."
        ) from None
    return [r for r in resources if isinstance(r, dict) and r.get("mode") == "managed"]


def _address(resource: dict[str, Any], instance: dict[str, Any]) -> str:
    base = f"{resource['type']}.{resource['name']}"
    if resource.get("module"):
        base = f"{resource['module']}.{base}"
    key = instance.get("index_key")
    if isinstance(key, str):
        return f"{base}[{json.dumps(key)}]"
    if isinstance(key, int):
        return f"{base}[{key}]"
    return base


def tainted(text: str) -> list[str]:
    """The addresses of every tainted resource. A deposed object, which a replace that was
    stopped leaves behind, is something this command has no way to finish, so it stops."""
    found = []
    for resource in _parse(text):
        for instance in resource.get("instances", []):
            if instance.get("deposed"):
                raise CloudError(
                    f"The state holds an object that a stopped replace left aside "
                    f"({_address(resource, instance)}). I never replace anything, so I can't "
                    "finish that. I changed nothing. Look at it with tofu by hand."
                )
            if instance.get("status") == "tainted":
                found.append(_address(resource, instance))
    return sorted(found)


def tainted_names(text: str) -> list[str]:
    """The same, as plans name them, whichever layout the state is in."""
    return sorted(plans.bare(address) for address in tainted(text))


def _attributes(text: str, kind: str, name: str) -> dict[str, Any]:
    for resource in _parse(text):
        if resource["type"] == kind and resource["name"] == name:
            for instance in resource.get("instances", []):
                return dict(instance.get("attributes", {}))
    return {}


def worker_of(text: str) -> dict[str, Any]:
    """What the state holds of the worker: its zone (from the machine, else the data volume,
    else the subnet, since an apply that was cut can leave the last two without the machine),
    the machine's type, the volume's size, and whether the machine itself is there."""
    machine = _attributes(text, "aws_instance", "worker")
    volume = _attributes(text, "aws_ebs_volume", "worker_data")
    subnet = _attributes(text, "aws_subnet", "worker")
    zone = (
        machine.get("availability_zone")
        or volume.get("availability_zone")
        or subnet.get("availability_zone")
    )
    return {
        "zone": str(zone) if zone else None,
        "instance_type": machine.get("instance_type"),
        "volume_gb": volume.get("size"),
        "machine": bool(machine),
    }


def worker_zone(text: str) -> str | None:
    """The zone of the worker machine the state holds, or None when it holds none."""
    for resource in _parse(text):
        if resource["type"] == "aws_instance" and resource["name"] == "worker":
            for instance in resource.get("instances", []):
                zone = instance.get("attributes", {}).get("availability_zone")
                if zone:
                    return str(zone)
    return None


def _function_variables(text: str | None, name: str) -> dict[str, Any] | None:
    found = _attributes(text, "aws_lambda_function", name) if text else {}
    if not found:
        return None
    blocks = found.get("environment") or [{}]
    return dict(blocks[0].get("variables") or {})


def deployed_limit(text: str | None, stored: int) -> int:
    """The hourly limit the token function in the state runs with: 10 when the function has no
    such variable, `stored` when the state has no token function."""
    variables = _function_variables(text, "broker")
    if variables is None:
        return stored
    value = str(variables.get("RELAY_BROKER_HOURLY_LIMIT", DEFAULT_HOURLY_LIMIT)).strip()
    return int(value) if value.isdigit() else stored


def deployed_advice(text: str | None, stored: list[str]) -> list[str]:
    """The advice repositories the API function in the state runs with, `stored` when the state
    has no API function."""
    variables = _function_variables(text, "api")
    if variables is None:
        return list(stored)
    return [
        part for part in str(variables.get("RELAY_ROUTING_REPOSITORIES", "")).split(",") if part
    ]


def deployed_scope(text: str | None, stored: Scope) -> Scope:
    """The advice scope the API function in the state runs with, `stored` when the state has no
    API function."""
    variables = _function_variables(text, "api")
    if variables is None:
        return stored
    excluded = str(variables.get("RELAY_ROUTING_EXCLUDED_REPOSITORIES", ""))
    limit = str(variables.get("RELAY_ROUTING_DAILY_LIMIT", DEFAULT_DAILY_LIMIT))
    return Scope(
        str(variables.get("RELAY_ROUTING_ALL_REPOSITORIES", "")) == "1",
        tuple(part for part in excluded.split(",") if part),
        int(limit) if limit.isdecimal() else stored.daily_limit,
    )


def untainted(text: str) -> str:
    """The same state with every tainted mark removed, for planning only."""
    document = json.loads(text)
    for resource in document["resources"]:
        for instance in resource.get("instances", []):
            if instance.get("status") == "tainted":
                del instance["status"]
    return json.dumps(document)

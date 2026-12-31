"""The reference manifests name the first version of each route policy; init writes the current one."""

from typing import Any


def on_current_policies(manifest: dict[str, Any]) -> dict[str, Any]:
    tasks = [
        task | {"route_policy": task["route_policy"].replace("@1", "@2")}
        for task in manifest["tasks"]
    ]
    return manifest | {"tasks": tasks}

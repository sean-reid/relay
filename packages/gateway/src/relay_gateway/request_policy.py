"""What a worker's request body may ask for. Refusals are explicit; nothing is rewritten."""

import json
from collections.abc import Mapping
from typing import Any

from relay_gateway.admission import RefusedError

_CLIENT_ROUTING_KEYS = ("fallbacks", "router_settings_override", "num_retries", "mock_response")
_CLIENT_TOOL_TYPES = ("custom", "bash_", "text_editor_", "memory_")


def check_body(body: Mapping[str, Any]) -> None:
    """Refuse features that change the price, the model, or the number of upstream calls."""
    for key in _CLIENT_ROUTING_KEYS:
        if key in body:
            raise RefusedError("routing", f"{key} is set by the gateway, not the request")
    if body.get("speed") not in (None, "standard"):
        raise RefusedError("premium_mode", f"speed {body['speed']!r} is not priced")
    if body.get("service_tier") not in (None, "auto", "standard_only"):
        raise RefusedError("premium_mode", f"service_tier {body['service_tier']!r} is not priced")
    if body.get("inference_geo") not in (None, "global"):
        raise RefusedError("premium_mode", f"inference_geo {body['inference_geo']!r} is not priced")
    for tool in body.get("tools") or ():
        kind = tool.get("type") if isinstance(tool, Mapping) else None
        if kind is not None and not kind.startswith(_CLIENT_TOOL_TYPES):
            raise RefusedError("server_tool", f"tool type {kind} bills per use and has no bound")
    if _has_long_cache(body):
        raise RefusedError("cache_ttl", "only five-minute cache writes are priced")


def _has_long_cache(node: object) -> bool:
    if isinstance(node, Mapping):
        control = node.get("cache_control")
        if isinstance(control, Mapping) and control.get("ttl") not in (None, "5m"):
            return True
        return any(_has_long_cache(value) for value in node.values())
    if isinstance(node, list | tuple):
        return any(_has_long_cache(item) for item in node)
    return False


COUNTED_FIELDS = (
    "model",
    "messages",
    "system",
    "tools",
    "tool_choice",
    "thinking",
    "output_config",
)


def byte_bound(body: Mapping[str, Any]) -> int:
    """A prompt-token ceiling that needs no provider: a token is at least one byte of text."""
    counted = {key: body[key] for key in COUNTED_FIELDS if key in body}
    return len(json.dumps(counted, ensure_ascii=False).encode())

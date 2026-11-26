"""What a worker's request may ask for. Refusals are explicit; nothing is rewritten."""

import json
from collections.abc import Mapping
from typing import Any

from relay_gateway.admission import RefusedError

COUNTED_FIELDS = (
    "model",
    "messages",
    "system",
    "tools",
    "tool_choice",
    "thinking",
    "output_config",
    "context_management",
)
_UNCOUNTED_FIELDS = (
    "max_tokens",
    "stream",
    "stop_sequences",
    "metadata",
    "temperature",
    "top_p",
    "top_k",
)
ALLOWED_FIELDS = frozenset(COUNTED_FIELDS + _UNCOUNTED_FIELDS)
# What the proxy itself adds to a request before the pre-call callback sees it.
PROXY_FIELDS = frozenset(
    {
        "disable_fallbacks",
        "drop_params",
        "litellm_call_id",
        "litellm_logging_obj",
        "litellm_metadata",
        "litellm_session_id",
        "litellm_trace_id",
        "provider_specific_header",
        "proxy_server_request",
        "secret_fields",
    }
)
_FORWARDED_HEADERS = frozenset({"anthropic-beta", "anthropic-version"})
_CLIENT_TOOL_TYPES = ("custom", "bash_", "text_editor_", "memory_")
_BINARY_BLOCKS = frozenset({"image", "document"})


def check_request(body: Mapping[str, Any], headers: Mapping[str, str]) -> None:
    """Refuse anything that changes the price, the model, or the number of upstream calls.

    `body` is the request exactly as the worker sent it, before the proxy adds anything. Only
    fields of the Messages API that have a known price are let through, so routing overrides,
    credential overrides, and premium modes have no way in.
    """
    for name in headers:
        if name.lower().startswith("x-litellm-"):
            raise RefusedError("routing", f"header {name} is not accepted from a worker")
    extra = sorted(set(body) - ALLOWED_FIELDS)
    if extra:
        raise RefusedError("field", f"request fields not served: {', '.join(extra)}")
    metadata = body.get("metadata")
    if metadata is not None and not (
        isinstance(metadata, Mapping) and set(metadata) <= {"user_id"}
    ):
        raise RefusedError("field", "metadata carries only user_id")
    tools = body.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise RefusedError("field", "tools is a list")
    for tool in tools or ():
        kind = tool.get("type") if isinstance(tool, Mapping) else ""
        if kind is None:
            continue
        if not isinstance(kind, str) or not kind.startswith(_CLIENT_TOOL_TYPES):
            raise RefusedError("server_tool", f"tool type {kind!r} bills per use and has no bound")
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


def has_binary_input(node: object) -> bool:
    """Whether the request carries images or documents, whose tokens are not their bytes."""
    if isinstance(node, Mapping):
        if node.get("type") in _BINARY_BLOCKS:
            return True
        return any(has_binary_input(value) for value in node.values())
    if isinstance(node, list | tuple):
        return any(has_binary_input(item) for item in node)
    return False


def byte_bound(body: Mapping[str, Any]) -> int:
    """A prompt-token ceiling for text that needs no provider: a token is at least one byte."""
    counted = {key: body[key] for key in COUNTED_FIELDS if key in body}
    return len(json.dumps(counted, ensure_ascii=False).encode())


def check_forwarded(data: Mapping[str, Any]) -> None:
    """Refuse what the proxy is about to forward if it holds anything the worker's body did not.

    This is the second look, at the request after the proxy has processed it: no field outside
    the Messages fields and the proxy's own, no caller-supplied credential, and no upstream
    header other than the provider's version and beta headers.
    """
    extra = sorted(set(data) - ALLOWED_FIELDS - PROXY_FIELDS)
    if extra:
        raise RefusedError("field", f"request fields not served: {', '.join(extra)}")
    supplied = (data.get("proxy_server_request") or {}).get("caller_credential_fields") or ()
    if supplied:
        raise RefusedError("field", f"credential overrides not served: {', '.join(supplied)}")
    for entry in data.get("provider_specific_header") or ():
        names = set((entry.get("extra_headers") or {}) if isinstance(entry, Mapping) else {"?"})
        if not names <= _FORWARDED_HEADERS:
            raise RefusedError("routing", "only the provider's version and beta headers pass")

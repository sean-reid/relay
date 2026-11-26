"""Provider usage normalized once, so no token is priced twice."""

from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import Field

from relay_domain.base import Contract


class Usage(Contract):
    uncached_input_tokens: int = Field(ge=0)
    cache_write_5m_tokens: int = Field(ge=0)
    cache_write_1h_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)

    @property
    def prompt_tokens(self) -> int:
        return (
            self.uncached_input_tokens
            + self.cache_write_5m_tokens
            + self.cache_write_1h_tokens
            + self.cache_read_tokens
        )


_STANDARD_MODES = {"speed": "standard", "service_tier": "standard", "inference_geo": "global"}


class UnpricedUsageError(Exception):
    """The response reports usage this gateway has no price for."""


def _count(raw: Mapping[str, Any], key: str) -> int:
    value = raw.get(key)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UnpricedUsageError(f"{key} is not a token count: {value!r}")
    return value


def normalize(raw: Mapping[str, Any]) -> Usage:
    """Map the provider's usage object onto disjoint token classes.

    `input_tokens` already excludes cached tokens. `cache_creation_input_tokens` is the total
    of the per-lifetime breakdown when one is present; without a breakdown it is all
    five-minute writes, the only lifetime the gateway admits.
    """
    created = _count(raw, "cache_creation_input_tokens")
    breakdown = raw.get("cache_creation")
    if isinstance(breakdown, Mapping):
        write_5m = _count(breakdown, "ephemeral_5m_input_tokens")
        write_1h = _count(breakdown, "ephemeral_1h_input_tokens")
        if "cache_creation_input_tokens" in raw and write_5m + write_1h != created:
            raise UnpricedUsageError(
                f"cache creation breakdown {write_5m}+{write_1h} disagrees with total {created}"
            )
    else:
        write_5m, write_1h = created, 0

    server_tools = raw.get("server_tool_use")
    if isinstance(server_tools, Mapping):
        billed = {name: count for name, count in server_tools.items() if count}
        if billed:
            raise UnpricedUsageError(f"server tool use has no price here: {billed}")

    for field, standard in _STANDARD_MODES.items():
        mode = raw.get(field)
        if mode is not None and mode != standard:
            raise UnpricedUsageError(
                f"{field} {mode!r} is billed at a rate this gateway has no price for"
            )

    return Usage(
        uncached_input_tokens=_count(raw, "input_tokens"),
        cache_write_5m_tokens=write_5m,
        cache_write_1h_tokens=write_1h,
        cache_read_tokens=_count(raw, "cache_read_input_tokens"),
        output_tokens=_count(raw, "output_tokens"),
    )


def merged_stream_usage(events: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The provider's final usage object for one streamed response, or None if it never came.

    `message_start` carries the prompt-side counts and each `message_delta` carries cumulative
    counts that replace them, so repeated or replayed events change nothing.
    """
    merged: dict[str, Any] = {}
    finished = False
    for event in events:
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message")
            usage = message.get("usage") if isinstance(message, Mapping) else None
        elif kind == "message_delta":
            usage = event.get("usage")
            finished = finished or isinstance(usage, Mapping)
        else:
            continue
        if isinstance(usage, Mapping):
            update = {key: value for key, value in usage.items() if value is not None}
            if "cache_creation" in update and "cache_creation_input_tokens" not in update:
                merged.pop("cache_creation_input_tokens", None)
            if "cache_creation_input_tokens" in update and "cache_creation" not in update:
                stale = merged.get("cache_creation")
                if not (isinstance(stale, Mapping) and stale.get("ephemeral_1h_input_tokens")):
                    merged.pop("cache_creation", None)
            merged.update(update)
    return merged if finished else None


def final_stream_usage(events: Iterable[Mapping[str, Any]]) -> Usage | None:
    """Final usage of one streamed response, or None if the stream never reported it."""
    merged = merged_stream_usage(events)
    return None if merged is None else normalize(merged)

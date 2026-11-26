"""LiteLLM callbacks that admit each request against the ledger and settle it afterward."""

import json
from collections.abc import AsyncGenerator, Mapping
from typing import Any

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth

from relay_gateway.admission import AttemptBinding, RefusedError
from relay_gateway.cost import RequestTooLargeError
from relay_gateway.ledger import InsufficientFundsError, LedgerError, RequestState
from relay_gateway.proxy_auth import BINDING_KEY
from relay_gateway.request_policy import byte_bound, check_body
from relay_gateway.runtime import current
from relay_gateway.stream import StreamObserver
from relay_gateway.usage import UnpricedUsageError, final_stream_usage

MESSAGES = "anthropic_messages"
_STATUS = {
    "revoked": 401,
    "model": 403,
    "concurrent": 429,
    "binding": 403,
}


def _binding(metadata: Mapping[str, Any]) -> AttemptBinding:
    return AttemptBinding.model_validate(metadata[BINDING_KEY])


def _betas(data: Mapping[str, Any]) -> tuple[str, ...]:
    headers = (data.get("proxy_server_request") or {}).get("headers") or {}
    raw = headers.get("anthropic-beta", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


class RelayHooks(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        self._streams: dict[str, StreamObserver] = {}

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict: UserAPIKeyAuth, response: Any, request_data: dict[str, Any]
    ) -> AsyncGenerator[Any, None]:
        observer = self._streams.setdefault(request_data["litellm_call_id"], StreamObserver())
        async for chunk in response:
            if isinstance(chunk, bytes | str):
                observer.feed(chunk)
            yield chunk

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: Any,
        data: dict[str, Any],
        call_type: str,
    ) -> dict[str, Any]:
        gateway = current()
        if call_type != MESSAGES:
            raise HTTPException(status_code=403, detail=f"{call_type} is not served")
        binding = _binding(user_api_key_dict.metadata)
        request_id = data["litellm_call_id"]
        try:
            check_body(data)
            try:
                prompt_tokens, counted_by = (
                    await gateway.count_tokens(data, _betas(data)),
                    "provider",
                )
            except Exception as error:
                prompt_tokens, counted_by = byte_bound(data), f"bytes ({type(error).__name__})"
            record = gateway.admitter.admit(
                binding,
                request_id,
                model=data.get("model", ""),
                prompt_tokens=prompt_tokens,
                max_tokens=data.get("max_tokens"),
            )
        except RefusedError as refused:
            self._audit("refused", binding, request_id, reason=refused.reason)
            raise HTTPException(_STATUS.get(refused.reason, 400), detail=str(refused)) from None
        except RequestTooLargeError as too_large:
            self._audit("refused", binding, request_id, reason="too_large")
            raise HTTPException(status_code=400, detail=str(too_large)) from None
        except InsufficientFundsError as short:
            self._audit("refused", binding, request_id, reason="funds", scope=short.scope)
            raise HTTPException(status_code=402, detail=f"budget: {short}") from None

        gateway.ledger.mark_sent(request_id)
        self._audit(
            "admitted",
            binding,
            request_id,
            reserved=record.reserved,
            prompt_tokens=prompt_tokens,
            counted_by=counted_by,
        )
        data["num_retries"] = 0
        data["disable_fallbacks"] = True
        return data

    async def async_log_success_event(
        self, kwargs: dict[str, Any], response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        gateway = current()
        found = self._open_request(kwargs)
        if found is None:
            return
        binding, request_id = found
        metadata = (kwargs.get("litellm_params") or {}).get("metadata") or {}
        if metadata.get("client_disconnected"):
            gateway.ledger.mark_unknown(request_id, "client disconnected before the final usage")
            self._audit("unknown", binding, request_id, reason="client_disconnected")
            return
        headers = kwargs.get("response_headers") or {}
        provider_id = headers.get("request-id") or getattr(response_obj, "id", None) or ""
        response_model, usage = _response_model(response_obj), _raw_usage(response_obj)
        if kwargs.get("stream"):
            observer = self._streams.pop(request_id, None)
            final = final_stream_usage(observer.events) if observer and observer.stopped else None
            if observer is None or final is None:
                gateway.ledger.mark_unknown(request_id, "the stream ended without final usage")
                self._audit("unknown", binding, request_id, reason="stream_incomplete")
                return
            response_model = observer.message.get("model") or response_model
            usage = _merged_stream_usage(observer.events)
        try:
            settlement = gateway.admitter.settle(
                binding,
                request_id,
                response_model=response_model,
                usage=usage,
                provider_request_id=provider_id,
            )
        except (UnpricedUsageError, LedgerError) as error:
            if gateway.ledger.record(request_id).state is RequestState.SENT:
                gateway.ledger.mark_unknown(request_id, str(error))
            self._audit("unknown", binding, request_id, reason=str(error))
            return
        self._audit(
            "settled",
            binding,
            request_id,
            settled=settlement.record.settled,
            provider_request_id=provider_id,
            response_model=settlement.response_model,
            model_matches=settlement.model_matches,
        )

    async def async_log_failure_event(
        self, kwargs: dict[str, Any], response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        gateway = current()
        found = self._open_request(kwargs)
        if found is None:
            return
        binding, request_id = found
        self._streams.pop(request_id, None)
        error = kwargs.get("exception")
        provider_error = _provider_error_type(error)
        if provider_error is not None:
            gateway.ledger.settle(request_id, 0, f"provider-error:{request_id}")
            self._audit("settled", binding, request_id, settled=0, provider_error=provider_error)
            return
        gateway.ledger.mark_unknown(request_id, f"{type(error).__name__}: {error}"[:300])
        self._audit("unknown", binding, request_id, reason=type(error).__name__)

    def _open_request(self, kwargs: Mapping[str, Any]) -> tuple[AttemptBinding, str] | None:
        """The binding and id of a request this gateway admitted and has not yet resolved."""
        request_id = kwargs.get("litellm_call_id")
        params = kwargs.get("litellm_params") or {}
        metadata = params.get("metadata") or params.get("litellm_metadata") or {}
        key_metadata = metadata.get("user_api_key_auth_metadata") or {}
        if not request_id or BINDING_KEY not in key_metadata:
            return None
        try:
            state = current().ledger.record(request_id).state
        except LedgerError:
            return None
        if state not in (RequestState.SENT, RequestState.UNKNOWN):
            return None
        return _binding(key_metadata), request_id

    def _audit(self, event: str, binding: AttemptBinding, request_id: str, **fields: Any) -> None:
        current().audit.append(
            {"event": event, "attempt": binding.attempt_scope, "request_id": request_id} | fields
        )


def _response_model(response_obj: Any) -> str:
    model = getattr(response_obj, "model", None) or ""
    return str(model).removeprefix("anthropic/")


def _raw_usage(response_obj: Any) -> dict[str, Any]:
    """Rebuild the provider's usage object from LiteLLM's, whose prompt count includes cache."""
    usage = response_obj.usage
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    created = getattr(usage, "cache_creation_input_tokens", 0) or 0
    raw: dict[str, Any] = {
        "input_tokens": usage.prompt_tokens - read - created,
        "cache_creation_input_tokens": created,
        "cache_read_input_tokens": read,
        "output_tokens": usage.completion_tokens,
    }
    details = getattr(
        getattr(usage, "prompt_tokens_details", None), "cache_creation_token_details", None
    )
    if details is not None:
        raw["cache_creation"] = {
            "ephemeral_5m_input_tokens": getattr(details, "ephemeral_5m_input_tokens", 0) or 0,
            "ephemeral_1h_input_tokens": getattr(details, "ephemeral_1h_input_tokens", 0) or 0,
        }
    for field in ("service_tier", "speed", "inference_geo"):
        value = getattr(usage, field, None)
        if value is not None:
            raw[field] = value
    return raw


def _merged_stream_usage(events: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for event in events:
        usage = event.get("usage") or (event.get("message") or {}).get("usage") or {}
        merged.update({key: value for key, value in usage.items() if value is not None})
    return merged


def _provider_error_type(error: object) -> str | None:
    """The provider's error type if the failure carries the provider's own error envelope.

    LiteLLM drops the response headers of an upstream error, so the envelope in the message is
    the only evidence that the provider answered and refused, which it does not bill.
    """
    text = str(error)
    start = text.find('{"type":"error"')
    if start < 0:
        return None
    try:
        envelope, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    kind = (envelope.get("error") or {}).get("type")
    return kind if isinstance(kind, str) else None


hooks = RelayHooks()

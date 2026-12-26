"""LiteLLM callbacks that admit each request against the ledger and settle it afterward."""

import json
import re
from collections.abc import AsyncGenerator, Mapping
from typing import Any

import litellm
from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth

from relay_domain.cost import RequestTooLargeError
from relay_domain.usage import UnpricedUsageError, merged_stream_usage, normalize
from relay_gateway.admission import AttemptBinding, RefusedError
from relay_gateway.ledger import InsufficientFundsError, Ledger, LedgerError, RequestState
from relay_gateway.provider_relay import ATTEMPT_HEADER, REQUEST_HEADER, SPEND_CAP_CODE
from relay_gateway.proxy_auth import BINDING_KEY
from relay_gateway.request_policy import (
    ALLOWED_FIELDS,
    byte_bound,
    check_forwarded,
    check_request,
    has_binary_input,
)
from relay_gateway.runtime import AWAY, REFUSED, SPEND_CAP, SPEND_LIMIT, current
from relay_gateway.stream import StreamObserver

MESSAGES = "anthropic_messages"
_MAX_OPEN_STREAMS = 1_000
BALANCE_MESSAGE = "credit balance is too low"
SPEND_LIMIT_WORDS = ("usage limit", "spend limit")
_STATUS = {"revoked": 401, "model": 403, "concurrent": 429, "binding": 403}
_PROVIDER_ERROR = re.compile(r"^litellm\.\w+: Anthropic(?:Error|Exception) - (\{.*)$", re.DOTALL)


def _shortfall(
    ledger: Ledger, binding: AttemptBinding, short: InsufficientFundsError
) -> tuple[str, bool]:
    """The first of the binding's scopes that settled and unknown requests alone leave short,
    else the scope that refused, and whether there is such a scope."""
    for scope in binding.scopes:
        allowance = ledger.allowance(scope)
        kept = sum(record.reserved for record in ledger.unresolved(scope))
        if allowance.limit - allowance.settled - kept < short.needed:
            return scope, True
    return short.scope, False


class RelayHooks(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        self._admitted: dict[str, AttemptBinding] = {}
        self._streams: dict[str, StreamObserver] = {}
        self._models: dict[str, str] = {}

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
        binding = AttemptBinding.model_validate(user_api_key_dict.metadata[BINDING_KEY])
        request_id = data["litellm_call_id"]
        headers: Mapping[str, str] = (data.get("proxy_server_request") or {}).get("headers") or {}
        body = {key: value for key, value in data.items() if key in ALLOWED_FIELDS}
        try:
            check_forwarded(data)
            check_request(body, headers)
            try:
                prompt_tokens = await gateway.count_tokens(body, _betas(headers))
                counted_by = "provider"
            except Exception as error:
                if has_binary_input(body):
                    raise RefusedError(
                        "uncounted", "images and documents need the provider's token count"
                    ) from error
                prompt_tokens, counted_by = byte_bound(body), f"bytes ({type(error).__name__})"
            record = gateway.admitter.admit(
                binding,
                request_id,
                model=body.get("model", ""),
                prompt_tokens=prompt_tokens,
                max_tokens=body.get("max_tokens"),
            )
        except RefusedError as refused:
            self._audit("refused", binding, request_id, reason=refused.reason)
            raise HTTPException(_STATUS.get(refused.reason, 400), detail=str(refused)) from None
        except RequestTooLargeError as too_large:
            self._audit("refused", binding, request_id, reason="too_large")
            raise HTTPException(status_code=400, detail=str(too_large)) from None
        except InsufficientFundsError as short:
            scope, settled_short = _shortfall(gateway.ledger, binding, short)
            self._audit(
                "refused",
                binding,
                request_id,
                reason="funds",
                scope=scope,
                settled_short=settled_short,
            )
            raise HTTPException(status_code=402, detail=f"budget: {short}") from None

        self._admitted[request_id] = binding
        self._models[request_id] = str(body.get("model", ""))
        try:
            gateway.ledger.mark_sent(request_id)
            self._audit(
                "admitted",
                binding,
                request_id,
                reserved=record.reserved,
                prompt_tokens=prompt_tokens,
                counted_by=counted_by,
            )
        except Exception:
            self._forget(request_id)
            if gateway.ledger.record(request_id).state is RequestState.RESERVED:
                gateway.ledger.release_unsent(request_id)
            else:
                gateway.ledger.mark_unknown(request_id, "the gateway failed after marking it sent")
            raise
        data["num_retries"] = 0
        data["extra_headers"] = {ATTEMPT_HEADER: binding.attempt_scope, REQUEST_HEADER: request_id}
        data["disable_fallbacks"] = True
        data["drop_params"] = False
        return data

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict: UserAPIKeyAuth, response: Any, request_data: dict[str, Any]
    ) -> AsyncGenerator[Any, None]:
        request_id = request_data.get("litellm_call_id") or ""
        observer = None
        if request_id in self._admitted:
            while len(self._streams) >= _MAX_OPEN_STREAMS:
                self._streams.pop(next(iter(self._streams)))
            observer = self._streams.setdefault(request_id, StreamObserver())
        settled = False
        async for chunk in response:
            if observer is not None and isinstance(chunk, bytes | str):
                observer.feed(chunk)
                if not settled and observer.stopped:
                    settled = True
                    self._settle_stream(request_id, observer, request_data)
            yield chunk

    def _settle_stream(
        self, request_id: str, observer: StreamObserver, request_data: Mapping[str, Any]
    ) -> None:
        """Settle a stream whose final usage has been seen, before the chunk that ends it goes
        out. A stream left unsettled here is resolved by the success or failure callback."""
        try:
            usage = merged_stream_usage(observer.events)
            provider_id = _response_headers(request_data).get("request-id")
            binding = self._open(request_id)
            if usage is None or not provider_id or binding is None:
                return
            self._streams.pop(request_id, None)
            current().completed(binding.attempt_scope)
            current().keep_rate_limits(binding.attempt_scope, _response_headers(request_data))
            try:
                self._settle(binding, request_id, observer.message, usage, str(provider_id))
            except Exception as error:
                self._unknown(binding, request_id, f"{type(error).__name__}: {error}")
        except Exception:
            return

    async def async_log_success_event(
        self, kwargs: dict[str, Any], response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        request_id = kwargs.get("litellm_call_id") or ""
        observer = self._streams.pop(request_id, None)
        binding = self._open(request_id)
        if binding is None:
            return
        self._note_success(binding, kwargs, response_obj, observer)
        try:
            self._settle_success(binding, request_id, kwargs, response_obj, observer)
        except Exception as error:
            self._unknown(binding, request_id, f"{type(error).__name__}: {error}")

    def _note_success(
        self,
        binding: AttemptBinding,
        kwargs: Mapping[str, Any],
        response_obj: Any,
        observer: StreamObserver | None,
    ) -> None:
        """Record the provider's answer as one only if it finished: a stream that ended without
        its final usage was cut short, which is the provider not serving. A client that went away
        says nothing about the provider."""
        metadata = (kwargs.get("litellm_params") or {}).get("metadata") or {}
        if metadata.get("client_disconnected"):
            return
        try:
            if kwargs.get("stream"):
                finished = (
                    observer is not None
                    and observer.stopped
                    and merged_stream_usage(observer.events) is not None
                )
            else:
                finished = isinstance(_raw_message(kwargs).get("usage"), Mapping)
        except Exception:
            finished = False
        if finished:
            current().completed(binding.attempt_scope)
        else:
            current().fault(binding.attempt_scope, AWAY)

    def _settle_success(
        self,
        binding: AttemptBinding,
        request_id: str,
        kwargs: Mapping[str, Any],
        response_obj: Any,
        observer: StreamObserver | None,
    ) -> None:
        metadata = (kwargs.get("litellm_params") or {}).get("metadata") or {}
        if metadata.get("client_disconnected"):
            self._unknown(binding, request_id, "client disconnected before the final usage")
            return
        headers = kwargs.get("response_headers") or {}
        if kwargs.get("stream"):
            usage = merged_stream_usage(observer.events) if observer and observer.stopped else None
            if observer is None or usage is None:
                self._unknown(binding, request_id, "the stream ended without final usage")
                return
            message = observer.message
        else:
            message = _raw_message(kwargs)
            usage = message.get("usage")
            if not isinstance(usage, Mapping):
                self._unknown(binding, request_id, "the provider's usage object was not available")
                return
        provider_id = headers.get("request-id") or message.get("id") or ""
        current().keep_rate_limits(binding.attempt_scope, headers)
        self._settle(binding, request_id, message, usage, provider_id)

    def _settle(
        self,
        binding: AttemptBinding,
        request_id: str,
        message: Mapping[str, Any],
        usage: Mapping[str, Any],
        provider_id: str,
    ) -> None:
        settlement = current().admitter.settle(
            binding,
            request_id,
            response_model=str(message.get("model") or ""),
            usage=usage,
            provider_request_id=provider_id,
        )
        self._forget(request_id)
        counted = normalize(usage)
        self._audit(
            "settled",
            binding,
            request_id,
            settled=settlement.record.settled,
            input_tokens=counted.prompt_tokens,
            output_tokens=counted.output_tokens,
            provider_request_id=provider_id,
            response_model=settlement.response_model,
            model_matches=settlement.model_matches,
        )

    async def async_log_failure_event(
        self, kwargs: dict[str, Any], response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        self._failed(kwargs.get("litellm_call_id") or "", kwargs.get("exception"))

    async def async_post_call_failure_hook(
        self,
        request_data: dict[str, Any],
        original_exception: Exception,
        user_api_key_dict: UserAPIKeyAuth,
        traceback_str: str | None = None,
    ) -> None:
        self._failed(request_data.get("litellm_call_id") or "", original_exception)

    def _failed(self, request_id: str, error: object) -> None:
        """Resolve a failed request. Both failure callbacks land here; the second is a no-op."""
        observer = self._streams.pop(request_id, None)
        binding = self._open(request_id)
        if binding is None:
            return
        model = self._models.get(request_id, "")
        if (limit := _spend_limit(error)) is not None:
            current().limited(binding.attempt_scope, *limit)
        elif (denial := _denial(error, model)) is not None:
            current().denied(binding.attempt_scope, denial)
        elif (fault := _provider_fault(error)) is not None:
            current().fault(binding.attempt_scope, fault)
        elif _balance_too_low(error):
            current().billing(binding.attempt_scope)
        else:
            current().answered(binding.attempt_scope)
        started = observer is not None and bool(observer.events)
        provider_error = None if started else _provider_error_type(error)
        if provider_error is None:
            self._unknown(binding, request_id, f"{type(error).__name__}: {error}"[:300])
            return
        try:
            current().ledger.settle(request_id, 0, f"provider-error:{request_id}")
        except LedgerError as conflict:
            self._unknown(binding, request_id, str(conflict))
            return
        self._forget(request_id)
        self._audit("settled", binding, request_id, settled=0, provider_error=provider_error)

    def _open(self, request_id: str) -> AttemptBinding | None:
        """The binding of a request this gateway admitted and has not yet resolved."""
        binding = self._admitted.get(request_id)
        if binding is None:
            return None
        if current().ledger.record(request_id).state is not RequestState.SENT:
            self._forget(request_id)
            return None
        return binding

    def _forget(self, request_id: str) -> None:
        self._admitted.pop(request_id, None)
        self._models.pop(request_id, None)

    def _unknown(self, binding: AttemptBinding, request_id: str, reason: str) -> None:
        self._forget(request_id)
        try:
            current().ledger.mark_unknown(request_id, reason)
        except LedgerError:
            return
        self._audit("unknown", binding, request_id, reason=reason)

    def _audit(self, event: str, binding: AttemptBinding, request_id: str, **fields: Any) -> None:
        current().record(event, binding.attempt_scope, request_id, **fields)


def _response_headers(request_data: Mapping[str, Any]) -> Mapping[str, Any]:
    """The provider's response headers, as the logging object keeps them for the success callback."""
    details = getattr(request_data.get("litellm_logging_obj"), "model_call_details", None)
    headers = details.get("response_headers") if isinstance(details, Mapping) else None
    return headers if isinstance(headers, Mapping) else {}


def _betas(headers: Mapping[str, str]) -> tuple[str, ...]:
    raw = headers.get("anthropic-beta", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _raw_message(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """The provider's own response body for a non-streamed call, or {} if it is not there."""
    response = kwargs.get("httpx_response")
    try:
        body = response.json() if response is not None else None
    except (ValueError, UnpricedUsageError, RuntimeError):
        body = None
    return body if isinstance(body, dict) else {}


def _provider_fault(error: object) -> str | None:
    """`refused` for a 401 or a 403 that is not a `permission_error` envelope, `away` for a
    connection failure, a timeout, a 5xx, or a 429 the request already waited out as far as it
    may, and None for any other failure. A rate-limit 429 reaches here only after the waits."""
    status = getattr(error, "status_code", None)
    if status in (401, 403):
        return REFUSED
    if isinstance(status, int) and (status == 429 or status >= 500):
        return AWAY
    if isinstance(error, litellm.exceptions.Timeout | litellm.exceptions.APIConnectionError):
        return AWAY
    return None


def _spend_limit(error: object) -> tuple[str, str] | None:
    """The kind of spend limit the provider's answer says is reached, with its message. The
    account's monthly cap is a 429 `rate_limit_error` whose `error.details.error_code` is
    `enforced_spend_limit_reached`. A limit the owner set is a 400 `invalid_request_error` with no
    code of its own, so it is told apart by its message saying usage or spend limit."""
    envelope = _provider_envelope(error)
    if envelope is None:
        return None
    detail = envelope["error"]
    said = str(detail.get("message", ""))
    status = getattr(error, "status_code", None)
    details = detail.get("details")
    code = details.get("error_code") if isinstance(details, dict) else None
    if status == 429 and detail.get("type") == "rate_limit_error" and code == SPEND_CAP_CODE:
        return SPEND_CAP, said
    if (
        status == 400
        and detail.get("type") == "invalid_request_error"
        and any(words in said.lower() for words in SPEND_LIMIT_WORDS)
    ):
        return SPEND_LIMIT, said
    return None


def _denial(error: object, model: str) -> str | None:
    """What the provider said to a 403, with the model the request named. A 403 is a
    `permission_error`: the key may lack access to one model, or to everything, and only the
    key's own requests tell which, so the denial is never taken as a refused key."""
    if getattr(error, "status_code", None) != 403:
        return None
    envelope = _provider_envelope(error)
    if envelope is None or envelope["error"].get("type") != "permission_error":
        return None
    said = str(envelope["error"].get("message", "")) or "no reason given"
    return f"the provider denied the key access to {model or 'the requested model'}: {said}"[:500]


def _provider_envelope(error: object) -> dict[str, Any] | None:
    """The provider's own error envelope, if the provider itself answered with an error.

    LiteLLM drops the response headers of an upstream error. What remains is an API status
    exception whose whole message, after LiteLLM's own prefix, is the provider's error
    envelope. Timeouts and connection failures are never taken as an answer.
    """
    if not isinstance(
        error,
        litellm.exceptions.APIError
        | litellm.exceptions.BadRequestError
        | litellm.exceptions.AuthenticationError
        | litellm.exceptions.RateLimitError
        | litellm.exceptions.InternalServerError
        | litellm.exceptions.ServiceUnavailableError
        | litellm.exceptions.PermissionDeniedError
        | litellm.exceptions.NotFoundError,
    ):
        return None
    if isinstance(error, litellm.exceptions.Timeout | litellm.exceptions.APIConnectionError):
        return None
    status = getattr(error, "status_code", None)
    if not isinstance(status, int) or status < 400:
        return None
    match = _PROVIDER_ERROR.match(str(error))
    if match is None:
        return None
    try:
        envelope, end = json.JSONDecoder().raw_decode(match.group(1))
    except ValueError:
        return None
    if match.group(1)[end:].strip() or not isinstance(envelope, dict):
        return None
    if envelope.get("type") != "error" or not isinstance(envelope.get("error"), dict):
        return None
    return envelope


def _provider_error_type(error: object) -> str | None:
    envelope = _provider_envelope(error)
    kind = None if envelope is None else envelope["error"].get("type")
    return kind if isinstance(kind, str) else None


def _balance_too_low(error: object) -> bool:
    """Whether the provider answered a 400 whose error message says the credit balance is too
    low. The provider gives that failure no error code of its own: it is a 400
    `invalid_request_error`, told apart only by its message, which the provider writes."""
    envelope = _provider_envelope(error)
    if envelope is None or getattr(error, "status_code", None) != 400:
        return False
    detail = envelope["error"]
    if detail.get("type") != "invalid_request_error":
        return False
    return BALANCE_MESSAGE in str(detail.get("message", "")).lower()


hooks = RelayHooks()


def registered() -> bool:
    """Whether the hook is installed exactly once in every list litellm runs it from.

    `callbacks` carries the pre-call, streaming, and post-call failure hooks;
    `_async_success_callback` and `_async_failure_callback` carry settlement.
    """
    return all(
        sum(callback is hooks for callback in callbacks) == 1
        for callbacks in (
            litellm.callbacks,
            litellm._async_success_callback,
            litellm._async_failure_callback,
        )
    )

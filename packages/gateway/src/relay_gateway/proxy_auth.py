"""LiteLLM custom auth: an attempt credential is the only key the proxy accepts."""

from fastapi import Request
from litellm.proxy._types import ProxyException, UserAPIKeyAuth

from relay_gateway.admission import RefusedError
from relay_gateway.credentials import credential_hash
from relay_gateway.request_policy import check_request
from relay_gateway.runtime import current

BINDING_KEY = "relay_binding"
_ALLOWED_PATHS = ("/v1/messages", "/v1/messages/count_tokens")


def _refuse(message: str, code: int) -> ProxyException:
    kind = "authentication_error" if code == 401 else "permission_error"
    return ProxyException(message=message, type=kind, param=None, code=code)


async def user_api_key_auth(request: Request, api_key: str) -> UserAPIKeyAuth:
    from relay_gateway.proxy_hooks import registered

    gateway = current()
    if not registered():
        raise _refuse("the metering hook is not installed; nothing is served", 403)
    token = api_key.removeprefix("Bearer ").strip()
    binding = gateway.credentials.resolve(token, gateway.clock())
    if binding is None:
        raise _refuse("unknown, expired, or revoked attempt credential", 401)
    if request.url.path not in _ALLOWED_PATHS:
        raise _refuse(f"{request.url.path} is not served to attempt credentials", 403)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise _refuse("the request body is a JSON object", 403)
    if body.get("model") != binding.model:
        gateway.audit.append(
            {"event": "refused", "attempt": binding.attempt_scope, "reason": "model"}
        )
        raise _refuse(f"attempt is pinned to {binding.model}", 403)
    if request.url.path == "/v1/messages":
        try:
            check_request(body, request.headers)
        except RefusedError as refused:
            gateway.audit.append(
                {"event": "refused", "attempt": binding.attempt_scope, "reason": refused.reason}
            )
            raise ProxyException(
                message=str(refused), type="invalid_request_error", param=None, code=400
            ) from None
    return UserAPIKeyAuth(
        api_key=credential_hash(token),
        user_id=binding.attempt_scope,
        key_alias=binding.attempt_id,
        models=[binding.model],
        metadata={BINDING_KEY: binding.model_dump(mode="json"), "disable_fallbacks": True},
    )

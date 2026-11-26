"""The LiteLLM proxy configuration, generated from the pinned catalog."""

from typing import Any

from relay_gateway.pricing import PriceCatalog

PROVIDER_KEY_ENV = "RELAY_PROVIDER_API_KEY"


def render_config(catalog: PriceCatalog, *, api_base: str | None = None) -> dict[str, Any]:
    """One deployment per catalog model, custom auth, our callbacks, and no retries or fallbacks.

    The provider key is read from `RELAY_PROVIDER_API_KEY` in the trusted gateway process. It
    is not the variable a worker's own tooling looks for, so an inherited environment cannot
    hand it to one.
    """
    return {
        "model_list": [
            {
                "model_name": price.model,
                "litellm_params": {
                    "model": f"anthropic/{price.model}",
                    "api_base": api_base or catalog.provider_endpoint,
                    "api_key": f"os.environ/{PROVIDER_KEY_ENV}",
                    "max_retries": 0,
                },
            }
            for price in catalog.models
        ],
        "general_settings": {
            "custom_auth": "relay_gateway.proxy_auth.user_api_key_auth",
            "custom_auth_run_common_checks": True,
            "trusted_proxy_ranges": [],
            "cancel_on_disconnect": True,
        },
        "litellm_settings": {
            "callbacks": ["relay_gateway.proxy_hooks.hooks"],
            "suppress_startup_output": True,
        },
        "router_settings": {"num_retries": 0, "max_fallbacks": 0},
    }

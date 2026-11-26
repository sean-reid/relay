"""The LiteLLM proxy configuration, generated from the pinned catalog."""

from typing import Any

from relay_gateway.pricing import PriceCatalog


def render_config(catalog: PriceCatalog, *, api_base: str | None = None) -> dict[str, Any]:
    """One deployment per catalog model, custom auth, our callbacks, and no retries or fallbacks.

    The provider key is read from the environment of the trusted gateway process.
    """
    return {
        "model_list": [
            {
                "model_name": price.model,
                "litellm_params": {
                    "model": f"anthropic/{price.model}",
                    "api_base": api_base or catalog.provider_endpoint,
                    "api_key": "os.environ/ANTHROPIC_API_KEY",
                    "max_retries": 0,
                },
            }
            for price in catalog.models
        ],
        "general_settings": {
            "custom_auth": "relay_gateway.proxy_auth.user_api_key_auth",
            "cancel_on_disconnect": True,
        },
        "litellm_settings": {"callbacks": ["relay_gateway.proxy_hooks.hooks"]},
        "router_settings": {"num_retries": 0, "max_fallbacks": 0},
    }

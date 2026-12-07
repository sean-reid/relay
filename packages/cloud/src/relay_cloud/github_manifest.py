"""What relay's GitHub App asks for, and the page that sends it to GitHub."""

import hashlib
import html
import json
from base64 import b64encode
from typing import Any

from relay_publish.tokens import PERMISSIONS

HOMEPAGE = "https://github.com/sean-reid/relay"
DESCRIPTION = "Lets relay open pull requests."
MAX_NAME = 34
STYLE = (
    "body{font:16px system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem}"
    "button{font:inherit;padding:.8rem 1.2rem;min-height:44px}"
)
STYLE_HASH = "sha256-" + b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()


def manifest(name: str, redirect_url: str) -> dict[str, Any]:
    """No webhook and no events: relay never listens to GitHub. The permissions are the ones the
    token requests carry, so the App can be given no less and no more."""
    return {
        "name": name,
        "url": HOMEPAGE,
        "description": DESCRIPTION,
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(PERMISSIONS),
    }


def form_action(web: str, organization: str | None, state: str) -> str:
    base = f"{web}/organizations/{organization}" if organization else web
    return f"{base}/settings/apps/new?state={state}"


def start_page(action: str, document: dict[str, Any]) -> str:
    value = html.escape(json.dumps(document, separators=(",", ":")), quote=True)
    return (
        "<!doctype html><html lang=en><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>relay: make the GitHub App</title><style>{STYLE}</style>"
        "<h1>Make relay's GitHub App</h1>"
        "<p>GitHub will show you what the App can do before it exists. "
        "Check it, then click the green button there.</p>"
        f"<form method=post action='{html.escape(action, quote=True)}'>"
        f"<input type=hidden name=manifest value='{value}'>"
        "<button type=submit>Create the App on GitHub</button></form></html>"
    )


def done_page() -> str:
    return (
        "<!doctype html><html lang=en><meta charset=utf-8>"
        f"<title>relay</title><style>{STYLE}</style>"
        "<h1>Got it</h1><p>Go back to your terminal. You can close this tab.</p></html>"
    )


def another_page(settings: str) -> str:
    return (
        "<!doctype html><html lang=en><meta charset=utf-8>"
        f"<title>relay</title><style>{STYLE}</style>"
        "<h1>That was a second App</h1>"
        "<p>relay already has the App from this page. GitHub made another one that relay did "
        "not keep. Delete it here:</p>"
        f"<p>{html.escape(settings)}</p></html>"
    )

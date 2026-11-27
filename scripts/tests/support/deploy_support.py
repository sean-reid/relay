import json
from pathlib import Path
from typing import Any

CONFIG = b'{"apiUrl": "https://api.example.com"}\n'
STAMPED = 'const CACHE = "relay-shell-0123456789ab";\n'


def outputs_json(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "api_url": "https://api.example.com",
        "auth_url": "https://relay.auth.eu-west-1.amazoncognito.com",
        "dashboard_client_id": "client123",
        "api_scopes": ["relay-api/runs:read", "relay-api/runs:write"],
        "dashboard_bucket": "relay-dashboard-abc",
        "dashboard_distribution_id": "E123",
    }
    values.update(changes)
    return {name: {"value": value, "type": "string"} for name, value in values.items()}


def write_json(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(json.dumps(data))
    return path


def dist_with(root: Path, sw: str = STAMPED) -> Path:
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<html></html>")
    (root / "sw.js").write_text(sw)
    (root / "manifest.webmanifest").write_text("{}")
    (root / "assets" / "index-AbC123.js").write_text("x")
    (root / "favicon.ico").write_bytes(b"\0")
    return root

"""Outputs of the form an install of this record gives them, for the tests of `finish`."""

from typing import Any

from aws_sandbox import REGION
from relay_cloud.finish_outputs import settings_text

SCOPES = ["relay-api/runs:read", "relay-api/runs:write"]


def outputs_of(zone: str) -> dict[str, Any]:
    """Outputs of the form this install gives them, of things that are not in the account."""
    pool = f"{REGION}_Abcdefghi"
    api = f"https://abcdefghij.execute-api.{REGION}.amazonaws.com"
    auth = f"https://relay-abcd.auth.{REGION}.amazoncognito.com"
    issuer = f"https://cognito-idp.{REGION}.amazonaws.com/{pool}"
    client = "abcdefghij1234567890"
    return {
        "api_url": api,
        "auth_url": auth,
        "issuer_url": issuer,
        "cli_env": settings_text(
            {
                "api_url": api,
                "auth_url": auth,
                "issuer_url": issuer,
                "cli_client_id": client,
                "api_scopes": SCOPES,
            }
        ),
        "dashboard_url": "https://d111111abcdef8.cloudfront.net/",
        "dashboard_bucket": "relay-dashboard-0123abcd",
        "dashboard_distribution_id": "EABCDEFGHIJKL",
        "user_pool_id": pool,
        "dashboard_client_id": client,
        "cli_client_id": client,
        "api_scopes": SCOPES,
        "api_function_name": "relay-api",
        "table_name": "relay-main",
        "bucket_names": {
            "inputs": "relay-inputs-0123abcd",
            "evidence": "relay-evidence-0123abcd",
            "reports": "relay-reports-0123abcd",
        },
        "github_token_function_name": "relay-github-token",
        "notify_function_name": "relay-notify",
        "module_digest": "0123456789abcdef" * 4,
        "lifecycle_function_name": "relay-lifecycle",
        "worker_instance_id": "i-0123456789abcdef0",
        "worker_data_volume_id": "vol-0123456789abcdef0",
        "worker_zone": zone,
        "worker_ssm_parameters": ["/relay/secrets/provider-api-key"],
    }

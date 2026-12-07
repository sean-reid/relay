"""The owner's login, and the check that the API answers."""

import time
import urllib.error
import urllib.request
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError

HEALTH_ATTEMPTS = 6
HEALTH_PAUSE_SECONDS = 5


def user_exists(cognito: Any, pool_id: str, email: str) -> bool:
    try:
        cognito.admin_get_user(UserPoolId=pool_id, Username=email)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "UserNotFoundException":
            return False
        raise CloudError(f"Cognito refused to look up {email}. Run me again.") from None
    except BotoCoreError:
        raise CloudError("I couldn't reach Cognito to look up your login. Run me again.") from None
    return True


def ensure_user(cognito: Any, pool_id: str, email: str) -> bool:
    """True when the user was just created; Cognito then emails the temporary password."""
    if user_exists(cognito, pool_id, email):
        return False
    try:
        cognito.admin_create_user(
            UserPoolId=pool_id,
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
            DesiredDeliveryMediums=["EMAIL"],
        )
    except (ClientError, BotoCoreError) as error:
        code = (
            error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else None
        )
        raise CloudError(
            f"Cognito would not create the login for {email} ({code or type(error).__name__}). "
            "Run me again once that is fixed."
        ) from None
    return True


def check_health(api_url: str, *, pause: float = HEALTH_PAUSE_SECONDS) -> None:
    """Waits at most HEALTH_ATTEMPTS tries, pause seconds apart, for GET /health to answer 200."""
    last = "no answer"
    for attempt in range(HEALTH_ATTEMPTS):
        try:
            with urllib.request.urlopen(f"{api_url.rstrip('/')}/health", timeout=10) as reply:
                if reply.status == 200:
                    return
                last = f"status {reply.status}"
        except (urllib.error.URLError, OSError) as error:
            last = str(getattr(error, "reason", error))
        if attempt < HEALTH_ATTEMPTS - 1:
            time.sleep(pause)
    raise CloudError(
        f"The API did not answer GET /health ({last}) after {HEALTH_ATTEMPTS} tries. "
        "The install is in place; run me again in a few minutes to check it."
    )

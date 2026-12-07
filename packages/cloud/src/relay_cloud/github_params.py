"""The App's id and private key in Parameter Store, where the token function reads them.

Both are SecureStrings under the account's default key. The key never goes anywhere else.
"""

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.github_calls import AppKey
from relay_cloud.quiet import unlogged

ID_PARAMETER = "/relay/secrets/github-app-id"
KEY_PARAMETER = "/relay/secrets/github-app-key"


class StoreFailedError(CloudError):
    """The parameters could not be written."""


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "ClientError")


def _read(ssm: Any, name: str) -> str | None:
    try:
        with unlogged():
            return str(ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"])
    except ClientError as error:
        if _code(error) == "ParameterNotFound":
            return None
        raise CloudError(
            f"Parameter Store would not let me read {name} ({_code(error)}). I changed nothing."
        ) from None
    except BotoCoreError:
        raise CloudError(
            f"I couldn't reach Parameter Store to look for {name}. I changed nothing."
        ) from None


def read(ssm: Any) -> tuple[AppKey | None, bool]:
    """The stored App, and whether anything is stored at all. One without the other is not a
    usable App, so the key is None and the flag is True."""
    app_id = _read(ssm, ID_PARAMETER)
    pem = _read(ssm, KEY_PARAMETER)
    if app_id is None and pem is None:
        return None, False
    if not app_id or not app_id.strip() or not pem or not pem.strip():
        return None, True
    return AppKey(app_id.strip(), pem.encode()), True


def store(ssm: Any, key: AppKey, *, overwrite: bool) -> None:
    """The key first, then the id. An existing pair is replaced only with `overwrite`."""
    try:
        with unlogged():
            for name, value in ((KEY_PARAMETER, key.pem.decode()), (ID_PARAMETER, key.app_id)):
                ssm.put_parameter(Name=name, Value=value, Type="SecureString", Overwrite=overwrite)
    except ClientError as error:
        raise StoreFailedError(f"Parameter Store would not take it ({_code(error)}).") from None
    except BotoCoreError as error:
        raise StoreFailedError(
            f"I couldn't reach Parameter Store ({type(error).__name__})."
        ) from None

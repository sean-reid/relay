"""The App's id and private key in Parameter Store, where the token function reads them.

Both are SecureStrings under the account's default key. The key never goes anywhere else.
"""

from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.github_calls import AppKey
from relay_cloud.quiet import unlogged

ID_PARAMETER = "/relay/secrets/github-app-id"
KEY_PARAMETER = "/relay/secrets/github-app-key"


@dataclass(frozen=True)
class Stored:
    """What is in Parameter Store now. Either part can be missing."""

    app_id: str | None = None
    pem: str | None = field(default=None, repr=False)

    @property
    def anything(self) -> bool:
        return self.app_id is not None or self.pem is not None

    @property
    def key(self) -> AppKey | None:
        if self.app_id and self.app_id.strip() and self.pem and self.pem.strip():
            return AppKey(self.app_id.strip(), self.pem.encode())
        return None


class StoreFailedError(CloudError):
    """A write failed. `left` names the parameters that now hold the new value; it is empty when
    everything is as it was before."""

    def __init__(self, message: str, left: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.left = left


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


def read(ssm: Any) -> Stored:
    return Stored(_read(ssm, ID_PARAMETER), _read(ssm, KEY_PARAMETER))


def _put(ssm: Any, name: str, value: str, overwrite: bool) -> None:
    with unlogged():
        ssm.put_parameter(Name=name, Value=value, Type="SecureString", Overwrite=overwrite)


def _put_back(ssm: Any, name: str, old: str | None) -> bool:
    try:
        if old is None:
            with unlogged():
                ssm.delete_parameter(Name=name)
        else:
            _put(ssm, name, old, True)
    except ClientError as error:
        return _code(error) == "ParameterNotFound" and old is None
    except BotoCoreError:
        return False
    return True


def store(ssm: Any, key: AppKey, before: Stored) -> None:
    """The key first, then the id, over what `before` held. If a write fails, what was written
    is put back, and the error says which parameters could not be."""
    overwrite = before.anything
    old = {KEY_PARAMETER: before.pem, ID_PARAMETER: before.app_id}
    written: list[str] = []
    attempt = KEY_PARAMETER
    try:
        for attempt, value in ((KEY_PARAMETER, key.pem.decode()), (ID_PARAMETER, key.app_id)):
            _put(ssm, attempt, value, overwrite)
            written.append(attempt)
    except (ClientError, BotoCoreError) as error:
        why = (
            f"Parameter Store would not take it ({_code(error)})."
            if isinstance(error, ClientError)
            else f"I couldn't reach Parameter Store ({type(error).__name__})."
        )
        touched = [*written, attempt] if isinstance(error, BotoCoreError) else written
        stuck = tuple(n for n in reversed(touched) if not _put_back(ssm, n, old[n]))
        raise StoreFailedError(why, stuck) from None


def matches(ssm: Any, key: AppKey) -> bool:
    """Whether Parameter Store now returns exactly this pair."""
    stored = read(ssm).key
    return stored is not None and stored == key

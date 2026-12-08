"""The model provider's API key. It is read from a hidden prompt or a named environment variable,
held in this object, and written to Parameter Store as a SecureString after the owner's yes. It is
never in an argument, a variable, a file, a log or an error, and an existing one is never read."""

import getpass
import re
from collections.abc import Mapping
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import prompts
from relay_cloud.errors import CloudError

PARAMETER = "/relay/secrets/provider-api-key"
SHAPE = re.compile(r"^[\x21-\x7e]{20,512}$")
VARIABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ADVICE = (
    "Make a new API key just for relay, and give it a monthly limit at the provider. You can "
    "then revoke it without touching anything else."
)
PROBLEM = "20 to 512 printable characters with no spaces"


class Secret:
    """A value that prints as nothing."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def __repr__(self) -> str:
        return "Secret()"

    __str__ = __repr__

    def reveal(self) -> str:
        return self._value


def exists(ssm: Any) -> bool:
    """Whether the parameter is there, found by name without reading its value."""
    options: dict[str, Any] = {
        "ParameterFilters": [{"Key": "Name", "Option": "Equals", "Values": [PARAMETER]}]
    }
    try:
        while True:
            found = ssm.describe_parameters(**options)
            if found.get("Parameters"):
                return True
            if not found.get("NextToken"):
                return False
            options["NextToken"] = found["NextToken"]
    except (ClientError, BotoCoreError):
        raise CloudError(
            f"I couldn't look for {PARAMETER}. I changed nothing. Allow the profile to run "
            "ssm:DescribeParameters and run me again."
        ) from None


def _from_variable(name: str, environ: Mapping[str, str]) -> Secret:
    if not VARIABLE.match(name):
        raise CloudError("--provider-key-env must be the name of an environment variable.")
    value = environ.get(name, "").strip()
    if not value:
        raise CloudError(f"The environment variable {name} is not set, or is empty.")
    if not SHAPE.match(value):
        raise CloudError(f"The key in {name} is not the shape of an API key: {PROBLEM}.")
    return Secret(value)


def _prompt() -> Secret:
    if not prompts.interactive():
        raise CloudError(
            "I need the model provider's API key. Name an environment variable that holds it "
            "with --provider-key-env, or run me in a terminal and I'll ask."
        )
    prompts.say(ADVICE)
    while True:
        value = getpass.getpass("Model provider API key (hidden): ").strip()
        if SHAPE.match(value):
            return Secret(value)
        prompts.say(f"  That is not the shape of an API key: {PROBLEM}.")


def obtain(
    ssm: Any, *, variable: str | None, replace: bool, environ: Mapping[str, str]
) -> tuple[Secret | None, bool]:
    """The key to store, or None to keep the one in place, and whether one is already there."""
    there = exists(ssm)
    if there and not replace:
        return None, True
    if variable is not None:
        return _from_variable(variable, environ), there
    return _prompt(), there


def store(ssm: Any, key: Secret, *, replace: bool) -> bool:
    """Writes the key with the account's default Parameter Store key and says whether it did.
    Without `replace`, a key that appeared since the look is kept and False comes back."""
    try:
        ssm.put_parameter(
            Name=PARAMETER, Value=key.reveal(), Type="SecureString", Overwrite=replace
        )
        return True
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterAlreadyExists":
            return False
        raise CloudError(
            f"Parameter Store would not take the key ({_code(error)}). Nothing else was changed "
            "by this step. Run me again once that is fixed."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach Parameter Store to store the key ({type(error).__name__}). "
            "Run me again."
        ) from None


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "ClientError")

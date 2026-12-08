"""Taking off the two protections that live in AWS and not in a configuration: the table's deletion
protection and the user pool's. A call names a table or pool the verified state records, and
nothing found by name or tag. Both come off before anything is deleted.

The calls made to Cognito for one pool are DescribeUserPool and, unless DeletionProtection is
already off, UpdateUserPool with every setting that was read and that the call accepts. The call
resets what it is not sent, among them whether anyone may sign up, and the authenticator app,
which it cannot be sent. The pool is about to be deleted, so nothing checks or repairs that; if
the removal is cancelled, `up` plans the pool back to what the configuration says and applies it.
"""

from collections.abc import Callable
from typing import Any

import botocore.session
from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory

GONE = {"ResourceNotFoundException", "ResourceNotFound"}
SKIPPED = ("UserPoolId", "DeletionProtection", "PoolName")
PAIR = ("AdminCreateUserConfig", "UnusedAccountValidityDays")
OTHER_OF_PAIR = ("Policies", "PasswordPolicy", "TemporaryPasswordValidityDays")
TEMPLATE = "VerificationMessageTemplate"
TEMPLATED = ("EmailVerificationMessage", "EmailVerificationSubject", "SmsVerificationMessage")


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "an error")


def _message(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Message") or _code(error))


def _table_off(dynamodb: Any, name: str, guard: Callable[[], None]) -> bool:
    """True when the table's protection was on and is now off; a table that is gone or already
    unprotected is left alone."""
    try:
        if not dynamodb.describe_table(TableName=name)["Table"]["DeletionProtectionEnabled"]:
            return False
        guard()
        dynamodb.update_table(TableName=name, DeletionProtectionEnabled=False)
    except ClientError as error:
        if _code(error) in GONE:
            return False
        raise CloudError(
            f"DynamoDB would not change the deletion protection on {name} ({_code(error)}). "
            "Allow dynamodb:DescribeTable and dynamodb:UpdateTable and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach DynamoDB to change the protection on {name} "
            f"({type(error).__name__}). Run me again."
        ) from None
    return True


def _trim(value: Any, shape: Any) -> Any:
    """What the update call accepts of a value: only the members its shape has, nested ones too."""
    if shape.type_name == "structure" and isinstance(value, dict):
        return {k: _trim(v, shape.members[k]) for k, v in value.items() if k in shape.members}
    if shape.type_name == "list" and isinstance(value, list):
        return [_trim(v, shape.member) for v in value]
    return value


def _get(found: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        found = found.get(key) if isinstance(found, dict) else None
    return found


def settings_for_update(pool: dict[str, Any]) -> dict[str, Any]:
    """Every setting of the pool that UpdateUserPool accepts, from botocore's own input shape,
    nested members included, with PoolName from Name. AWS reads a pool back with settings that
    it refuses to take together, so the second of each pair is left out: UnusedAccountValidityDays
    when the temporary password validity is there, and the three verification messages when the
    verification message template is."""
    shape = (
        botocore.session.get_session()
        .get_service_model("cognito-idp")
        .operation_model("UpdateUserPool")
        .input_shape
    )
    assert shape is not None
    members = shape.members
    kept = {k: _trim(pool[k], members[k]) for k in members if k not in SKIPPED and k in pool}
    if "PoolName" in members and pool.get("Name"):
        kept["PoolName"] = pool["Name"]
    if _get(kept, OTHER_OF_PAIR) is not None and _get(kept, PAIR) is not None:
        del kept[PAIR[0]][PAIR[1]]
    if kept.get(TEMPLATE):
        for name in TEMPLATED:
            kept.pop(name, None)
    return kept


def _pool_off(cognito: Any, pool_id: str, guard: Callable[[], None]) -> bool:
    """True when the pool's protection was on and is now off."""
    try:
        pool = dict(cognito.describe_user_pool(UserPoolId=pool_id)["UserPool"])
        if pool.get("DeletionProtection") != "ACTIVE":
            return False
        guard()
        cognito.update_user_pool(
            UserPoolId=pool_id, DeletionProtection="INACTIVE", **settings_for_update(pool)
        )
    except ClientError as error:
        if _code(error) in GONE:
            return False
        if _code(error) == "InvalidParameterException":
            raise CloudError(
                f"Cognito refused the settings I sent back for the user pool {pool_id}: "
                f"{_message(error)} Nothing in the pool changed."
            ) from None
        raise CloudError(
            f"Cognito would not change the deletion protection on {pool_id} ({_code(error)}). "
            "Allow cognito-idp:DescribeUserPool and cognito-idp:UpdateUserPool and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach Cognito to change the protection on {pool_id} "
            f"({type(error).__name__}). Run me again."
        ) from None
    return True


def lift(
    dynamodb: Any,
    cognito: Any,
    inventory: Inventory,
    said: Callable[[str], None] = lambda text: None,
    guard: Callable[[], None] = lambda: None,
) -> list[str]:
    """Takes both protections off. Each is reported to `said` as soon as it is done, so what was
    done is known when the next one fails."""
    done = []
    for table in inventory.of("aws_dynamodb_table"):
        name = str(table.attributes.get("name") or "")
        if name and _table_off(dynamodb, name, guard):
            done.append(f"the table {name}")
            said(f"lifted the deletion protection on the table {name}")
    for pool in inventory.of("aws_cognito_user_pool"):
        if pool.id and _pool_off(cognito, pool.id, guard):
            done.append(f"the user pool {pool.id}")
            said(f"lifted the deletion protection on the user pool {pool.id}")
    return done

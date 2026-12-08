"""The two protections that live in AWS and not in a configuration: the table's deletion protection
and the user pool's. A call names a table or pool the verified state records, and nothing found by
name or tag. Lifting comes before anything is deleted, and a cancelled removal puts both back."""

from typing import Any

import botocore.session
from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory

GONE = {"ResourceNotFoundException", "ResourceNotFound"}
SKIPPED = ("UserPoolId", "DeletionProtection", "PoolName")
PAIR = ("AdminCreateUserConfig", "UnusedAccountValidityDays")
OTHER_OF_PAIR = ("Policies", "PasswordPolicy", "TemporaryPasswordValidityDays")
SAFETY = (
    ("sign-up", ("AdminCreateUserConfig", "AllowAdminCreateUserOnly"), "sign-up"),
    ("multi-factor sign-in", ("MfaConfiguration",), "sign-in"),
    ("password policy", ("Policies", "PasswordPolicy"), "sign-in"),
    (
        "first sign-in methods",
        ("Policies", "SignInPolicy", "AllowedFirstAuthFactors"),
        "sign-in",
    ),
)


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "an error")


def _lift_table(dynamodb: Any, name: str, on: bool) -> bool:
    try:
        dynamodb.update_table(TableName=name, DeletionProtectionEnabled=on)
    except ClientError as error:
        if _code(error) in GONE:
            return False
        raise CloudError(
            f"DynamoDB would not change the deletion protection on {name} ({_code(error)}). "
            "Allow dynamodb:UpdateTable and run me again."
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
    nested members included, with PoolName from Name. AWS reads a pool back with
    UnusedAccountValidityDays and a temporary password validity together, and refuses to take
    that pair, so the first is left out when the second is there."""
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
    return kept


def _read(cognito: Any, pool_id: str) -> dict[str, Any]:
    return dict(cognito.describe_user_pool(UserPoolId=pool_id)["UserPool"])


def _differences(before: dict[str, Any], after: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [
        (what, page, f"{_get(before, path)!r} before, {_get(after, path)!r} now")
        for what, path, page in SAFETY
        if _get(before, path) != _get(after, path)
    ]


def set_pool_protection(cognito: Any, pool_id: str, protection: str, region: str) -> bool:
    """Sets the pool's deletion protection and nothing else. UpdateUserPool resets every setting
    it is not sent, among them whether anyone may sign up and whether a second factor is asked,
    so every setting it accepts is sent back, and the pool is read again to see that sign-up,
    multi-factor, the password policy and the first factors are as they were. A difference is
    put back once, and if it will not go back the run stops and says what is open now."""
    try:
        before = _read(cognito, pool_id)
        kept = settings_for_update(before)
        cognito.update_user_pool(UserPoolId=pool_id, DeletionProtection=protection, **kept)
        found = _differences(before, _read(cognito, pool_id))
        if found:
            cognito.update_user_pool(UserPoolId=pool_id, DeletionProtection=protection, **kept)
            found = _differences(before, _read(cognito, pool_id))
    except ClientError as error:
        if _code(error) in GONE:
            return False
        raise CloudError(
            f"Cognito would not change the deletion protection on {pool_id} ({_code(error)}). "
            "Allow cognito-idp:DescribeUserPool and cognito-idp:UpdateUserPool and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach Cognito to change the protection on {pool_id} "
            f"({type(error).__name__}). Run me again."
        ) from None
    if found:
        raise CloudError(_open(pool_id, region, found))
    return True


def _open(pool_id: str, region: str, found: list[tuple[str, str, str]]) -> str:
    said = "; ".join(f"its {what} is {how}" for what, _, how in found)
    pages = " and ".join(sorted({f"the {page.capitalize()} page" for _, page, _ in found}))
    base = f"https://{region}.console.aws.amazon.com/cognito/v2/idp/user-pools/{pool_id}"
    links = ", ".join(sorted({f"{base}/{page}?region={region}" for _, page, _ in found}))
    return (
        f"Changing the deletion protection of the user pool {pool_id} changed the login: {said}, "
        "and putting it back did not work. Nothing has been deleted. Fix it in the console, on "
        f"{pages} of the pool ({links}), and run me again."
    )


def lift(dynamodb: Any, cognito: Any, inventory: Inventory, region: str) -> list[str]:
    """What was lifted, as sentences. A table or pool that is already gone is skipped."""
    return _set(dynamodb, cognito, inventory, region, False, "INACTIVE")


def restore(dynamodb: Any, cognito: Any, inventory: Inventory, region: str) -> list[str]:
    """Turns both protections on again, for a removal that is cancelled."""
    return _set(dynamodb, cognito, inventory, region, True, "ACTIVE")


def _set(
    dynamodb: Any, cognito: Any, inventory: Inventory, region: str, table_on: bool, pool: str
) -> list[str]:
    done = []
    for table in inventory.of("aws_dynamodb_table"):
        name = str(table.attributes.get("name") or "")
        if name and _lift_table(dynamodb, name, table_on):
            done.append(f"the table {name}")
    for found in inventory.of("aws_cognito_user_pool"):
        if found.id and set_pool_protection(cognito, found.id, pool, region):
            done.append(f"the user pool {found.id}")
    return done

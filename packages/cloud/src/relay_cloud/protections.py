"""The two protections that live in AWS and not in a configuration: the table's deletion protection
and the user pool's. A call names a table or pool the verified state records, and nothing found by
name or tag. Lifting comes before anything is deleted, and a cancelled removal puts back what was
there, as the marker recorded it.

The calls made to Cognito for one pool, in order, are:

1. DescribeUserPool. If DeletionProtection is already what is wanted, nothing else is called.
2. GetUserPoolMfaConfig, because the authenticator app is not in DescribeUserPool.
3. UpdateUserPool, with every setting from step 1 that the call accepts and the protection.
4. DescribeUserPool and GetUserPoolMfaConfig, compared on sign-up, multi-factor, the password
   policy, the first sign-in methods and the authenticator app.
5. Only if they differ: UpdateUserPool again, then SetUserPoolMfaConfig with what step 2 read if
   the authenticator app or multi-factor differs, then step 4 again. If something still differs
   the run stops and says what is open.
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
MFA_PARTS = ("MfaConfiguration", "SmsMfaConfiguration", "SoftwareTokenMfaConfiguration")
SAFETY = (
    ("sign-up", ("AdminCreateUserConfig", "AllowAdminCreateUserOnly"), "sign-up"),
    ("multi-factor sign-in", ("MfaConfiguration",), "sign-in"),
    ("authenticator app", ("SoftwareTokenMfaConfiguration",), "sign-in"),
    ("password policy", ("Policies", "PasswordPolicy"), "sign-in"),
    (
        "first sign-in methods",
        ("Policies", "SignInPolicy", "AllowedFirstAuthFactors"),
        "sign-in",
    ),
)


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "an error")


def _message(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Message") or _code(error))


def _table_protected(dynamodb: Any, name: str) -> bool | None:
    try:
        return bool(dynamodb.describe_table(TableName=name)["Table"]["DeletionProtectionEnabled"])
    except ClientError as error:
        if _code(error) in GONE:
            return None
        raise CloudError(
            f"DynamoDB would not describe the table {name} ({_code(error)}). Allow "
            "dynamodb:DescribeTable and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach DynamoDB to read the table {name} ({type(error).__name__}). "
            "Run me again."
        ) from None


def _set_table(dynamodb: Any, name: str, on: bool) -> bool:
    """True when the table was changed; a table that is gone or already so is left alone."""
    if _table_protected(dynamodb, name) in (None, on):
        return False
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


def _read(cognito: Any, pool_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The pool, and its multi-factor setting, which includes the authenticator app."""
    pool = dict(cognito.describe_user_pool(UserPoolId=pool_id)["UserPool"])
    mfa = cognito.get_user_pool_mfa_config(UserPoolId=pool_id)
    return pool, {k: mfa[k] for k in MFA_PARTS if mfa.get(k) is not None}


def _differences(
    before: tuple[dict[str, Any], dict[str, Any]], after: tuple[dict[str, Any], dict[str, Any]]
) -> list[tuple[str, str, str]]:
    found = []
    for what, path, page in SAFETY:
        was = _get({**before[0], **before[1]}, path)
        now = _get({**after[0], **after[1]}, path)
        if was != now:
            found.append((what, page, f"{was!r} before, {now!r} now"))
    return found


def _put_back_mfa(cognito: Any, pool_id: str, mfa: dict[str, Any]) -> None:
    if mfa:
        cognito.set_user_pool_mfa_config(UserPoolId=pool_id, **mfa)


def set_pool_protection(cognito: Any, pool_id: str, protection: str, region: str) -> bool:
    """Sets the pool's deletion protection and nothing else, and says whether it changed it. See
    the module's note for the calls. UpdateUserPool resets every setting it is not sent, and the
    authenticator app is not something it can be sent, so sign-up, multi-factor, the
    authenticator app, the password policy and the first sign-in methods are read again and put
    back once; if one will not go back the run stops and says what is open now."""
    updated = False
    try:
        before = _read(cognito, pool_id)
        if before[0].get("DeletionProtection") == protection:
            return False
        kept = settings_for_update(before[0])
        cognito.update_user_pool(UserPoolId=pool_id, DeletionProtection=protection, **kept)
        updated = True
        found = _differences(before, _read(cognito, pool_id))
        if found:
            cognito.update_user_pool(UserPoolId=pool_id, DeletionProtection=protection, **kept)
            _put_back_mfa(cognito, pool_id, before[1])
            found = _differences(before, _read(cognito, pool_id))
    except ClientError as error:
        if _code(error) in GONE:
            return False
        if _code(error) == "InvalidParameterException":
            raise CloudError(
                f"Cognito refused the settings I sent back for the user pool {pool_id}: "
                f"{_message(error)} "
                + (
                    "The first update had gone through, so look at the pool in the console."
                    if updated
                    else "Nothing in the pool changed."
                )
            ) from None
        raise CloudError(
            f"Cognito would not change the deletion protection on {pool_id} ({_code(error)}). "
            "Allow cognito-idp:DescribeUserPool, cognito-idp:UpdateUserPool, "
            "cognito-idp:GetUserPoolMfaConfig and cognito-idp:SetUserPoolMfaConfig and run me "
            "again."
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
        f"and putting it back did not work. Fix it in the console, on {pages} of the pool "
        f"({links}), and run me again."
    )


def snapshot(dynamodb: Any, cognito: Any, inventory: Inventory) -> dict[str, Any]:
    """The protections as they are, for the marker, so that a cancel puts back exactly them."""
    tables: dict[str, bool] = {}
    for table in inventory.of("aws_dynamodb_table"):
        name = str(table.attributes.get("name") or "")
        protected = _table_protected(dynamodb, name) if name else None
        if protected is not None:
            tables[name] = protected
    pools: dict[str, str] = {}
    for pool in inventory.of("aws_cognito_user_pool"):
        try:
            found = cognito.describe_user_pool(UserPoolId=pool.id)["UserPool"]
        except ClientError as error:
            if _code(error) in GONE:
                continue
            raise CloudError(
                f"Cognito would not describe the user pool {pool.id} ({_code(error)}). Allow "
                "cognito-idp:DescribeUserPool and run me again."
            ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach Cognito to read the pool {pool.id} ({type(error).__name__})."
            ) from None
        pools[pool.id] = str(found.get("DeletionProtection") or "INACTIVE")
    return {"tables": tables, "pools": pools}


def lift(
    dynamodb: Any,
    cognito: Any,
    inventory: Inventory,
    region: str,
    said: Callable[[str], None] = lambda text: None,
) -> list[str]:
    """Takes both protections off. Each is reported to `said` as soon as it is done, so what was
    done is known when the next one fails."""
    done = []
    for table in inventory.of("aws_dynamodb_table"):
        name = str(table.attributes.get("name") or "")
        if name and _set_table(dynamodb, name, False):
            done.append(f"the table {name}")
            said(f"lifted the deletion protection on the table {name}")
    for pool in inventory.of("aws_cognito_user_pool"):
        if pool.id and set_pool_protection(cognito, pool.id, "INACTIVE", region):
            done.append(f"the user pool {pool.id}")
            said(f"lifted the deletion protection on the user pool {pool.id}")
    return done


def restore(
    dynamodb: Any, cognito: Any, inventory: Inventory, region: str, before: dict[str, Any]
) -> list[str]:
    """Puts both protections back as the marker recorded them. With nothing recorded they go on."""
    done = []
    tables = before.get("tables") or {}
    pools = before.get("pools") or {}
    for table in inventory.of("aws_dynamodb_table"):
        name = str(table.attributes.get("name") or "")
        if name and _set_table(dynamodb, name, bool(tables.get(name, True))):
            done.append(f"the table {name}")
    for pool in inventory.of("aws_cognito_user_pool"):
        if pool.id and set_pool_protection(
            cognito, pool.id, str(pools.get(pool.id, "ACTIVE")), region
        ):
            done.append(f"the user pool {pool.id}")
    return done

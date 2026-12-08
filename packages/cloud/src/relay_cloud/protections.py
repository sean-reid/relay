"""Lifting the two protections that live in AWS and not in a configuration: the table's deletion
protection and the user pool's. Each call names a table or pool the verified state records, and
nothing found by name or tag."""

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory

GONE = {"ResourceNotFoundException", "ResourceNotFound"}
UPDATABLE = (
    "Policies",
    "LambdaConfig",
    "AutoVerifiedAttributes",
    "SmsVerificationMessage",
    "EmailVerificationMessage",
    "EmailVerificationSubject",
    "VerificationMessageTemplate",
    "SmsAuthenticationMessage",
    "UserAttributeUpdateSettings",
    "MfaConfiguration",
    "DeviceConfiguration",
    "EmailConfiguration",
    "SmsConfiguration",
    "UserPoolTags",
    "AdminCreateUserConfig",
    "UserPoolAddOns",
    "AccountRecoverySetting",
)


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "an error")


def lift(dynamodb: Any, cognito: Any, inventory: Inventory) -> list[str]:
    """What was lifted, as sentences. A table or pool that is already gone is skipped."""
    done = []
    for table in inventory.of("aws_dynamodb_table"):
        name = str(table.attributes.get("name") or "")
        if not name:
            continue
        try:
            dynamodb.update_table(TableName=name, DeletionProtectionEnabled=False)
            done.append(f"the table {name}")
        except ClientError as error:
            if _code(error) not in GONE:
                raise CloudError(
                    f"DynamoDB would not lift the deletion protection on {name} ({_code(error)}). "
                    "Whatever was done before this stays done. Allow dynamodb:UpdateTable and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach DynamoDB to lift the protection on {name} "
                f"({type(error).__name__}). Run me again."
            ) from None
    for pool in inventory.of("aws_cognito_user_pool"):
        if pool.id and _lift_pool(cognito, pool.id):
            done.append(f"the user pool {pool.id}")
    return done


def _settings(pool: dict[str, Any]) -> dict[str, Any]:
    return {key: pool[key] for key in UPDATABLE if key in pool}


def _read(cognito: Any, pool_id: str) -> dict[str, Any]:
    return dict(cognito.describe_user_pool(UserPoolId=pool_id)["UserPool"])


def _lift_pool(cognito: Any, pool_id: str) -> bool:
    """Lifts the pool's deletion protection and nothing else. UpdateUserPool resets every setting
    it is not sent, among them whether anyone may sign up and whether a second factor is asked,
    so the call sends back every setting it accepts, and the pool is read again to see that none
    changed. A change is put back once, and if it will not go back the run stops saying so."""
    try:
        kept = _settings(_read(cognito, pool_id))
        cognito.update_user_pool(UserPoolId=pool_id, DeletionProtection="INACTIVE", **kept)
        changed = _changed(kept, _read(cognito, pool_id))
        if changed:
            cognito.update_user_pool(UserPoolId=pool_id, DeletionProtection="INACTIVE", **kept)
            changed = _changed(kept, _read(cognito, pool_id))
    except ClientError as error:
        if _code(error) in GONE:
            return False
        raise CloudError(
            f"Cognito would not lift the deletion protection on {pool_id} ({_code(error)}). "
            "Whatever was done before this stays done. Allow cognito-idp:DescribeUserPool and "
            "cognito-idp:UpdateUserPool and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach Cognito to lift the protection on {pool_id} "
            f"({type(error).__name__}). Run me again."
        ) from None
    if changed:
        signup = any("AdminCreateUserConfig" in item for item in changed)
        raise CloudError(
            f"Lifting the protection on the user pool {pool_id} changed its {', '.join(changed)}"
            f"{', so anyone may now sign up to the login' if signup else ''}, and putting them "
            "back did not work. Look at the pool in the console and fix it before you leave it "
            "like this. The pool is about to be deleted either way."
        )
    return True


def _changed(kept: dict[str, Any], after: dict[str, Any]) -> list[str]:
    return [key for key in kept if after.get(key) != kept[key]]

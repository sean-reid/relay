"""Lifting the two protections that live in AWS and not in a configuration: the table's deletion
protection and the user pool's. Each call names a table or pool the verified state records, and
nothing found by name or tag."""

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory

GONE = {"ResourceNotFoundException", "ResourceNotFound"}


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
                    "Nothing was deleted. Allow dynamodb:UpdateTable and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach DynamoDB to lift the protection on {name} "
                f"({type(error).__name__}). Run me again."
            ) from None
    for pool in inventory.of("aws_cognito_user_pool"):
        if not pool.id:
            continue
        try:
            cognito.update_user_pool(UserPoolId=pool.id, DeletionProtection="INACTIVE")
            done.append(f"the user pool {pool.id}")
        except ClientError as error:
            if _code(error) not in GONE:
                raise CloudError(
                    f"Cognito would not lift the deletion protection on {pool.id} "
                    f"({_code(error)}). Nothing was deleted. Allow cognito-idp:UpdateUserPool "
                    "and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach Cognito to lift the protection on {pool.id} "
                f"({type(error).__name__}). Run me again."
            ) from None
    return done

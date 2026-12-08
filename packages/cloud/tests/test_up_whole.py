"""Is a resource whole after a cut and a finish? Its settings are read back and compared.

OpenTofu saves a resource that was cut short with the values it planned, not the values AWS has.
The command finishes it by planning on a refresh from AWS, so a setting that the follow-up calls
never applied must show up as a change and be applied. This cuts the table, the user pool and
the buckets between their create and the calls that follow it, finishes them, and compares what
the stand-in holds with a clean install's.
"""

from typing import Any

import pytest
from stand_in_state import Standard
from whole_checks import cut_and_finish, settings

from aws_sandbox import Sandbox
from stand_in_world import Moto

pytestmark = pytest.mark.tofu

HELD = {
    "dynamodb:UpdateContinuousBackups": "aws_dynamodb_table.",
    "cognito-idp:SetUserPoolMfaConfig": "aws_cognito_user_pool.",
    "s3:ListTagsForResource": "aws_s3_bucket.",
}


@pytest.fixture(scope="module")
def clean(standard: Standard) -> dict[str, Any]:
    """What the stand-in holds after one uninterrupted install."""
    standard.restore()
    return settings(standard.moto)


def test_what_a_cut_leaves_unapplied_is_applied_when_the_table_pool_and_buckets_are_finished(
    world: tuple[Moto, Sandbox], clean: dict[str, Any]
) -> None:
    cut_and_finish(world, HELD, clean, unapplied_first=True)

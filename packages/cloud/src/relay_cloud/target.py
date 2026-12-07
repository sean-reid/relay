"""Which region a command works in."""

from collections.abc import Mapping

import boto3
from botocore.exceptions import BotoCoreError

from relay_cloud import prompts
from relay_cloud.errors import CloudError


def region_for(profile: str | None, region: str | None, environ: Mapping[str, str]) -> str:
    if region:
        return prompts.ask("Region", "--region", prompts.REGION, "like us-west-2", given=region)
    try:
        configured = boto3.session.Session(profile_name=profile).region_name
    except BotoCoreError:
        raise CloudError(
            f"The profile {profile or environ.get('AWS_PROFILE')} is not in your AWS "
            "config. "
            "Check the name, or run `aws configure list-profiles`."
        ) from None
    return prompts.ask(
        "Region", "--region", prompts.REGION, "like us-west-2", given=None, default=configured
    )

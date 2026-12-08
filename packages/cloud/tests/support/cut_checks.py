"""What a run that was cut short or failed leaves in the stand-in, and how to read it."""

from aws_sandbox import REGION
from relay_cloud import bucket, states
from stand_in_world import ACCOUNT, Moto

STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
TOPIC = "aws_sns_topic.owner"
TABLE = "aws_dynamodb_table.main"
POOL = "aws_cognito_user_pool.main"


def platform_state(moto: Moto) -> str:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="platform/terraform.tfstate")
    return str(body["Body"].read().decode())


def one_of_everything(moto: Moto) -> None:
    assert len(moto.client("sns").list_topics()["Topics"]) == 2
    assert moto.client("dynamodb").list_tables()["TableNames"] == ["relay-main"]
    names = [f["FunctionName"] for f in moto.client("lambda").list_functions()["Functions"]]
    assert sorted(names) == [
        "relay-api",
        "relay-github-token",
        "relay-lifecycle",
        "relay-notify",
    ]
    assert len(moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]) == 1
    assert len(moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]) == 1
    assert states.tainted(platform_state(moto)) == []


def finish_line(output: str) -> str:
    """The line that names what an earlier run left half made, whether it is finished or kept."""
    marks = ("Finish:", "Kept as it is:")
    return next(line for line in output.splitlines() if line.strip().startswith(marks))


def finish_lines(output: str) -> str:
    """Every line that names what an earlier run left half made, finished or kept as it is."""
    marks = ("Finish:", "Kept as it is:")
    return "\n".join(line for line in output.splitlines() if line.strip().startswith(marks))

"""What the tests of `down` share: running the command, and reading what it leaves."""

import uuid
from typing import Any

from an_install import READ_ARGS, STATE_BUCKET, Installed

from stand_in_world import ACCOUNT, Moto, Result, Terminal, run_without_terminal

CONFIRM = ["--confirm-account", ACCOUNT]
STEPS = ("marker", "rule", "worker", "protections", "emptied", "plan")


def down(installed: Installed, *args: str, stop: str | None = None) -> Result:
    return run_without_terminal(
        installed.sandbox, [*READ_ARGS, *CONFIRM, *args], stop_after=stop, command="down"
    )


def names(installed: Installed) -> dict[str, str]:
    """The data buckets by purpose, and the dashboard's, as the state records them."""
    found = {str(r.index): r.id for r in installed.inventory().of("aws_s3_bucket") if r.index}
    found["dashboard"] = installed.inventory().one("aws_s3_bucket", "dashboard").id  # type: ignore[union-attr]
    return found


def seed(installed: Installed) -> None:
    """Versions, a delete marker and an unfinished upload in each data bucket, and three runs."""
    s3 = installed.moto.client("s3")
    for bucket in (names(installed)[k] for k in ("inputs", "evidence", "reports")):
        s3.put_object(Bucket=bucket, Key="a/1.txt", Body=b"x" * 100)
        s3.put_object(Bucket=bucket, Key="a/1.txt", Body=b"y" * 100)
        s3.put_object(Bucket=bucket, Key="b.txt", Body=b"z")
        s3.delete_object(Bucket=bucket, Key="b.txt")
        s3.create_multipart_upload(Bucket=bucket, Key="big.bin")
    table = installed.inventory().attribute("aws_dynamodb_table", "main", "name")
    ddb = installed.moto.client("dynamodb")
    for number in range(3):
        run = str(uuid.uuid4())
        ddb.put_item(
            TableName=table,
            Item={
                "pk": {"S": f"RUN#{run}"},
                "sk": {"S": "RUN"},
                "gsi1pk": {"S": "RUNS"},
                "gsi1sk": {"S": f"2026-12-0{number + 1}#{run}"},
                "record": {"S": "{}"},
            },
        )


def versions(moto: Moto, bucket: str) -> int:
    s3 = moto.client("s3")
    found = s3.list_object_versions(Bucket=bucket)
    uploads = s3.list_multipart_uploads(Bucket=bucket).get("Uploads", [])
    return len(found.get("Versions", [])) + len(found.get("DeleteMarkers", [])) + len(uploads)


def left(moto: Moto) -> dict[str, Any]:
    """What the stand-in still holds of the platform, by service."""
    return {
        "tables": moto.client("dynamodb").list_tables()["TableNames"],
        "pools": moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"],
        "functions": moto.client("lambda").list_functions()["Functions"],
        "buckets": [
            b["Name"]
            for b in moto.client("s3").list_buckets()["Buckets"]
            if b["Name"] != STATE_BUCKET
        ],
        "distributions": moto.client("cloudfront")
        .list_distributions()
        .get("DistributionList", {})
        .get("Items", []),
        "roles": [r["RoleName"] for r in moto.client("iam").list_roles()["Roles"]],
        "instances": [
            i
            for r in moto.client("ec2").describe_instances()["Reservations"]
            for i in r["Instances"]
            if i["State"]["Name"] != "terminated"
        ],
        "topics": moto.client("sns").list_topics()["Topics"],
        "parameters": [
            p["Name"]
            for p in moto.client("ssm").describe_parameters(
                ParameterFilters=[{"Key": "Path", "Option": "Recursive", "Values": ["/relay"]}]
            )["Parameters"]
            if not p["Name"].startswith("/relay/secrets/")
        ],
    }


FUNCTION = "relay-lifecycle"
TWO = ["--email", "owner@example.com", "--month-limit-usd", "5"]


def settings_of(installed: Installed) -> dict[str, Any]:
    """Every setting a removal turns off and `up` must put back."""
    moto = installed.moto
    held = moto.client("lambda").get_function_concurrency(FunctionName=FUNCTION)
    pool = installed.inventory().one("aws_cognito_user_pool", "main")
    assert pool is not None
    idp = moto.client("cognito-idp")
    found = idp.describe_user_pool(UserPoolId=pool.id)["UserPool"]
    mfa = idp.get_user_pool_mfa_config(UserPoolId=pool.id)
    return {
        "rule": installed.rule_state(),
        "concurrency": held.get("ReservedConcurrentExecutions"),
        "table": installed.table_protected(),
        "pool protection": found.get("DeletionProtection"),
        "sign-up": found["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"],
        "multi-factor": found.get("MfaConfiguration"),
        "authenticator app": mfa.get("SoftwareTokenMfaConfiguration"),
        "password policy": found["Policies"]["PasswordPolicy"],
    }


def kill_at(installed: Installed, action: str, args: list[str], *, after: str) -> None:
    """Runs down, holds it at the call, and kills it with SIGKILL there: the call is dropped
    unprocessed, as when a machine dies as it sends it."""
    moto = installed.moto
    moto.hold(action)
    terminal = Terminal(installed.sandbox, [*args, *CONFIRM], None, command="down")
    try:
        terminal.wait_for(after)
        moto.wait_held(action)
        terminal.process.kill()
    finally:
        moto.release(action, abandon=True)
    terminal.finish()


def started(installed: Installed, args: list[str], stop: str | None = None) -> Terminal:
    """A run of down on a terminal, to be held and watched while another command runs beside it."""
    return Terminal(installed.sandbox, [*args, *CONFIRM], stop, command="down")


def second(installed: Installed, args: list[str], *rest: str, stop: str | None = None) -> Result:
    """A command run as the second profile, whose calls the stand-in's hold can let through."""
    return run_without_terminal(
        installed.sandbox, [*args, *CONFIRM, *rest], stop_after=stop, command="down"
    )


def pool_settings(moto: Moto, pool_id: str) -> dict[str, Any]:
    """What an update of the pool would reset, and its authenticator app: the pool must be as
    secure after the removal turned off its protection as it was before."""
    from relay_cloud import protections

    idp = moto.client("cognito-idp")
    pool = idp.describe_user_pool(UserPoolId=pool_id)["UserPool"]
    return {
        "sent": {k: v for k, v in protections.settings_for_update(pool).items() if v},
        "authenticator": protections._authenticator(idp, pool_id),
    }

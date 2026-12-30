"""`relay-cloud notify ntfy` against moto, in process, and its test notice through the notify
function to a local ntfy server."""

import io
import json
import re
import zipfile
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from pushover_server import Reply, serving
from typer.testing import CliRunner

from relay_cloud import main, ntfy_params, prompts
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.notify_command import DIRECT_BODY, NotifyOptions, notify_ntfy
from relay_domain import ntfy
from relay_notify import handler

REGION = "eu-west-2"
TOPIC = "octo-example-topic-0123"
TOKEN = "tk_octoexampletoken0123"


@pytest.fixture(autouse=True)
def account(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.setattr(prompts, "interactive", lambda: True)
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
        iam = boto3.client("iam")
        iam.create_user(UserName="owner")
        key = iam.create_access_key(UserName="owner")["AccessKey"]
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", key["AccessKeyId"])
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", key["SecretAccessKey"])
        monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
        yield


def function(sends: bool = True) -> None:
    """A notify function whose live version has, or lacks, the ntfy parameter names."""
    iam = boto3.client("iam")
    trust = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "lambda.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }
            ],
        }
    )
    role = iam.create_role(RoleName="relay-notify", AssumeRolePolicyDocument=trust)
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("handler.py", "")
    lam = boto3.client("lambda", region_name=REGION)
    variables = {ntfy_params.SENDS: ntfy_params.TOPIC} if sends else {"OTHER": "x"}
    lam.create_function(
        FunctionName="relay-notify",
        Runtime="python3.12",
        Role=role["Role"]["Arn"],
        Handler="handler.handle",
        Code={"ZipFile": package.getvalue()},
        Environment={"Variables": variables},
    )
    version = lam.publish_version(FunctionName="relay-notify")["Version"]
    lam.create_alias(FunctionName="relay-notify", Name="live", FunctionVersion=version)


def stored() -> dict[str, str]:
    ssm = boto3.client("ssm", region_name=REGION)
    found = ssm.get_parameters(Names=list(ntfy_params.ALL), WithDecryption=True)
    assert all(p["Type"] == "SecureString" for p in found["Parameters"])
    return {p["Name"]: p["Value"] for p in found["Parameters"]}


def run(answer: str = "yes", environ: dict[str, str] | None = None, **options: Any) -> int:
    chosen = NotifyOptions(region=REGION, **options)
    return notify_ntfy(chosen, environ=environ or {}, read=lambda _: answer)


def test_a_new_topic_is_stored_encrypted_after_yes_and_its_link_printed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    function()
    assert run() == 0
    topic = stored()[ntfy_params.TOPIC]
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", topic)
    assert set(stored()) == {ntfy_params.TOPIC}
    assert f"https://ntfy.sh/{topic}" in capsys.readouterr().out


def test_no_answer_but_yes_stores_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    function()
    assert run("no") == 1
    assert stored() == {}
    assert "Subscribe" not in capsys.readouterr().out


def test_with_no_terminal_nothing_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    function()
    monkeypatch.setattr(prompts, "interactive", lambda: False)
    with pytest.raises(CloudError, match="no terminal"):
        run()
    assert stored() == {}


def test_a_stored_topic_is_kept_unless_new_or_topic_says_otherwise(
    capsys: pytest.CaptureFixture[str],
) -> None:
    function()
    run(topic=TOPIC)
    capsys.readouterr()
    assert run("no") == 0
    assert f"https://ntfy.sh/{TOPIC}" in capsys.readouterr().out
    run(new=True)
    assert stored()[ntfy_params.TOPIC] != TOPIC
    assert "(replaces the topic there)" in capsys.readouterr().out


def test_a_server_and_a_token_are_stored_and_the_token_is_never_printed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    function()
    run(
        topic=TOPIC,
        url="https://ntfy.example.com/",
        token_env="MY_NTFY_TOKEN",
        environ={"MY_NTFY_TOKEN": TOKEN},
    )
    assert stored() == {
        ntfy_params.TOPIC: TOPIC,
        ntfy_params.URL: "https://ntfy.example.com",
        ntfy_params.TOKEN: TOKEN,
    }
    said = capsys.readouterr()
    assert f"https://ntfy.example.com/{TOPIC}" in said.out
    assert TOKEN not in said.out + said.err


@pytest.mark.parametrize(
    "options",
    [
        {"topic": "short"},
        {"url": "http://ntfy.example.com"},
        {"token_env": "UNSET_VARIABLE"},
        {"topic": TOPIC, "new": True},
        {"remove": True, "test": True},
        {"remove": True, "direct": True},
    ],
)
def test_a_flag_that_is_wrong_is_refused_and_nothing_is_stored(options: dict[str, Any]) -> None:
    function()
    with pytest.raises(CloudError):
        run(**options)
    assert stored() == {}


@pytest.mark.parametrize("sends", [None, False])
def test_an_install_whose_function_cannot_send_yet_is_told_to_update(sends: bool | None) -> None:
    if sends is not None:
        function(sends)
    with pytest.raises(CloudError, match="relay cloud up" if sends is None else "update"):
        run()
    assert stored() == {}


def connection_that_refuses(monkeypatch: pytest.MonkeyPatch, operation: str, name: str) -> None:
    """Every SSM client refuses `operation` on the parameter `name`."""
    real = Connection.client

    def client(self: Connection, service: str, **options: Any) -> Any:
        made = real(self, service, **options)
        if service != "ssm":
            return made
        allowed = getattr(made, operation)

        def refuse(**call: Any) -> Any:
            if name in (call.get("Name"), *call.get("Names", [])):
                raise ClientError({"Error": {"Code": "AccessDeniedException"}}, operation)
            return allowed(**call)

        setattr(made, operation, refuse)
        return made

    monkeypatch.setattr(Connection, "client", client)


@pytest.mark.parametrize(
    ("operation", "action", "options"),
    [
        ("get_parameter", "ssm:GetParameter", {}),
        ("put_parameter", "ssm:PutParameter", {"new": True}),
        ("delete_parameters", "ssm:DeleteParameters", {"remove": True}),
    ],
)
def test_credentials_that_may_not_touch_a_parameter_are_told_which_and_what_to_allow(
    monkeypatch: pytest.MonkeyPatch, operation: str, action: str, options: dict[str, Any]
) -> None:
    function()
    run(topic=TOPIC)
    connection_that_refuses(monkeypatch, operation, ntfy_params.TOPIC)
    with pytest.raises(CloudError) as raised:
        run(**options)
    assert ntfy_params.TOPIC in str(raised.value)
    assert action in str(raised.value)
    assert TOPIC not in str(raised.value)


def private_server() -> None:
    run(
        topic=TOPIC,
        url="https://ntfy.example.com",
        token_env="T",
        environ={"T": TOKEN},
    )


def test_a_change_of_server_deletes_the_token_of_the_old_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    function()
    private_server()
    capsys.readouterr()
    run(url="https://other.example.com")
    assert stored() == {
        ntfy_params.TOPIC: TOPIC,
        ntfy_params.URL: "https://other.example.com",
    }
    assert f"Delete {ntfy_params.TOKEN}" in capsys.readouterr().out


@pytest.mark.parametrize("failing", [ntfy_params.URL, ntfy_params.TOPIC])
def test_a_move_that_stops_halfway_leaves_no_topic_for_the_function_to_use(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    function()
    private_server()
    connection_that_refuses(monkeypatch, "put_parameter", failing)
    with pytest.raises(CloudError):
        run(url=ntfy.NTFY, new=True)
    assert ntfy_params.TOPIC not in stored()
    assert ntfy_params.TOKEN not in stored()


def test_a_move_that_stops_at_the_new_token_never_keeps_the_old_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function()
    private_server()
    real = Connection.client
    connection_that_refuses(monkeypatch, "put_parameter", ntfy_params.TOKEN)
    with pytest.raises(CloudError, match=f"pass --topic {TOPIC}"):
        run(url="https://other.example.com", token_env="T", environ={"T": "tk_new"})
    monkeypatch.setattr(Connection, "client", real)
    run(url="https://other.example.com", topic=TOPIC)
    assert stored() == {
        ntfy_params.TOPIC: TOPIC,
        ntfy_params.URL: "https://other.example.com",
    }


def test_a_new_token_that_is_refused_on_the_same_server_leaves_no_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function()
    private_server()
    connection_that_refuses(monkeypatch, "put_parameter", ntfy_params.TOKEN)
    with pytest.raises(CloudError, match="sends nothing to ntfy"):
        run(token_env="T", environ={"T": "tk_new"})
    assert ntfy_params.TOPIC not in stored()


OTHER = "octo-example-topic-4567"


@pytest.mark.parametrize(
    ("options", "flag"), [({"new": True}, "--new"), ({"topic": OTHER}, "your --topic")]
)
def test_a_stopped_move_to_another_topic_names_the_old_one_as_the_way_to_keep_the_address(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], flag: str
) -> None:
    function()
    private_server()
    real = Connection.client
    connection_that_refuses(monkeypatch, "put_parameter", ntfy_params.TOKEN)
    with pytest.raises(CloudError) as raised:
        run(token_env="T", environ={"T": "tk_new"}, **options)
    said = str(raised.value)
    assert f"pass --topic {TOPIC} in place of {flag}." in said
    (intended,) = re.findall(rf"For the new address, pass --topic (\S+) in place of {flag}", said)
    assert intended != TOPIC
    assert intended == options.get("topic", intended)
    monkeypatch.setattr(Connection, "client", real)
    assert run(topic=TOPIC, token_env="T", environ={"T": "tk_new"}) == 0
    assert stored()[ntfy_params.TOPIC] == TOPIC


def test_remove_deletes_the_settings_after_yes(capsys: pytest.CaptureFixture[str]) -> None:
    function()
    run(topic=TOPIC, url="https://ntfy.example.com")
    assert run("no", remove=True) == 1
    assert len(stored()) == 2
    assert run(remove=True) == 0
    assert stored() == {}
    capsys.readouterr()
    assert run("no", remove=True) == 0
    assert "nothing to remove" in capsys.readouterr().out


def test_the_test_notice_goes_through_the_owner_topic_and_the_function_to_ntfy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function()
    sns = boto3.client("sns", region_name=REGION)
    sqs = boto3.client("sqs", region_name=REGION)
    topic = sns.create_topic(Name="relay-owner")["TopicArn"]
    queue = sqs.create_queue(QueueName="seen")["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=arn["Attributes"]["QueueArn"])
    with serving() as server:
        server.reply = Reply(body='{"id":"abc123"}')
        assert run(topic=TOPIC, url=server.base_url, test=True) == 0
        (received,) = sqs.receive_message(QueueUrl=queue)["Messages"]
        for variable, name in zip(handler.NTFY_PARAMETERS, ntfy_params.ALL, strict=True):
            monkeypatch.setenv(variable, name)
        monkeypatch.setenv(handler.TOKEN_PARAMETER, "/relay/secrets/pushover-api-token")
        monkeypatch.setenv(handler.USER_PARAMETER, "/relay/secrets/pushover-user-key")
        monkeypatch.delenv(handler.TABLE, raising=False)
        handler.notifier.cache_clear()
        try:
            handler.handle({"Records": [{"Sns": json.loads(received["Body"])}]})
        finally:
            handler.notifier.cache_clear()
        (seen,) = server.seen
        assert json.loads(seen.raw)["title"] == "relay test"


def test_the_command_is_under_notify_and_says_what_it_does() -> None:
    result = CliRunner().invoke(main.app, ["notify", "ntfy", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "until you type yes" in " ".join(result.output.split())


@pytest.mark.parametrize(
    ("status", "code", "said"),
    [(200, 0, "accepted the direct test notice"), (403, 1, "ntfy refused the message (403)")],
)
def test_direct_posts_one_fixed_sentence_with_the_stored_token_and_says_the_answer(
    capsys: pytest.CaptureFixture[str], status: int, code: int, said: str
) -> None:
    function()
    with serving() as server:
        server.reply = Reply(status=status, body='{"id":"abc123"}')
        run(topic=TOPIC, url=server.base_url, token_env="T", environ={"T": TOKEN})
        capsys.readouterr()
        assert run("no", direct=True) == code
        (seen,) = server.seen
    assert json.loads(seen.raw)["message"] == DIRECT_BODY
    assert seen.headers["authorization"] == f"Bearer {TOKEN}"
    out = capsys.readouterr().out
    assert said in out
    assert TOKEN not in out

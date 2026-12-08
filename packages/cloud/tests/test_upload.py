"""How the packages reach the functions: in parts to the state bucket first, then by S3 location.

The stand-in refuses a package sent in the request above 4 MB for the owner's profile, closing the
connection as AWS did, so a package sent that way cannot come back unnoticed."""

import _thread
import hashlib
import os
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from botocore.exceptions import ConnectionClosedError
from botocore.stub import Stubber
from deploy_api import DeployError, Location, check_package, deploy

from aws_sandbox import REGION, Sandbox
from relay_cloud import artifacts, lambdas, prompts, update
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.parts import API, BROKER
from relay_cloud.plans import Plan
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto

BUCKET = "state-bucket-for-the-packages"
SIZE = 18 * 1024 * 1024


@pytest.fixture
def stand_in(world: tuple[Moto, Sandbox]) -> tuple[Moto, Any]:
    moto, _ = world
    s3 = moto.client("s3")
    s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    client = Connection("stand-in", REGION, StandIn(moto.endpoint)).client("s3", patient=True)
    return moto, client


@pytest.fixture
def package(tmp_path: Path) -> Path:
    path = tmp_path / "relay-api.zip"
    path.write_bytes(os.urandom(SIZE))
    return path


def parts(moto: Moto) -> dict[int, int]:
    """How many times each part number was sent."""
    found: dict[int, int] = {}
    for call in moto.calls():
        if call["action"] == "s3:UploadPart":
            number = int(call["query"].split("partNumber=")[1].split("&")[0])
            found[number] = found.get(number, 0) + 1
    return found


def actions(moto: Moto) -> list[str]:
    return [call["action"] for call in moto.calls()]


def test_a_package_goes_up_in_parts_of_five_megabytes_and_is_found_there_next_time(
    stand_in: tuple[Moto, Any], package: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moto, s3 = stand_in
    key, version = artifacts.upload(s3, BUCKET, package, ACCOUNT)
    assert parts(moto) == {1: 1, 2: 1, 3: 1, 4: 1}
    assert actions(moto).count("s3:CreateMultipartUpload") == 1
    assert actions(moto).count("s3:CompleteMultipartUpload") == 1
    assert moto.client("s3").head_object(Bucket=BUCKET, Key=key)["ContentLength"] == SIZE
    out = capsys.readouterr().out
    assert out.strip() == "Uploading the API package, 18 MB."
    moto.forget_calls()
    assert artifacts.upload(s3, BUCKET, package, ACCOUNT) == (key, version)
    assert moto.writes() == []
    assert "Uploading" not in capsys.readouterr().out


def test_parts_that_lose_their_answer_are_sent_again_and_only_those(
    stand_in: tuple[Moto, Any], package: Path
) -> None:
    moto, s3 = stand_in
    moto.drop_parts(2, 4)
    key, _ = artifacts.upload(s3, BUCKET, package, ACCOUNT)
    assert parts(moto) == {1: 1, 2: 2, 3: 1, 4: 2}
    body = moto.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read()
    assert hashlib.sha256(body).digest() == hashlib.sha256(package.read_bytes()).digest()


def test_a_line_that_keeps_dropping_ends_in_a_plain_message_and_the_next_run_works(
    stand_in: tuple[Moto, Any], package: Path
) -> None:
    moto, s3 = stand_in
    moto.drop("s3:UploadPart")
    with pytest.raises(CloudError) as error:
        artifacts.upload(s3, BUCKET, package, ACCOUNT)
    assert str(error.value) == (
        f"I couldn't upload the API package to {BUCKET} (the connection kept dropping). No "
        "function was changed. Run me again; an upload that stopped halfway is started over."
    )
    assert moto.client("s3").list_multipart_uploads(Bucket=BUCKET).get("Uploads", []) == []
    moto.undrop("s3:UploadPart")
    key, _ = artifacts.upload(s3, BUCKET, package, ACCOUNT)
    assert moto.client("s3").head_object(Bucket=BUCKET, Key=key)["ContentLength"] == SIZE


def test_ctrl_c_stops_at_once_aborts_the_upload_and_says_no_function_changed(
    stand_in: tuple[Moto, Any], package: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moto, s3 = stand_in
    moto.hold("s3:UploadPart")
    timer = threading.Timer(1.5, _thread.interrupt_main)
    timer.start()
    began = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            artifacts.upload(s3, BUCKET, package, ACCOUNT)
    finally:
        timer.cancel()
        moto.release("s3:UploadPart")
    assert time.monotonic() - began < 15
    assert moto.client("s3").list_multipart_uploads(Bucket=BUCKET).get("Uploads", []) == []
    assert "No function was changed." in capsys.readouterr().out


def test_progress_is_said_at_a_terminal_and_not_without_one(
    stand_in: tuple[Moto, Any],
    package: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moto, s3 = stand_in
    monkeypatch.setattr(artifacts, "REPORT_SECONDS", 0.0)
    monkeypatch.setattr(prompts, "interactive", lambda: True)
    moto.hold("s3:UploadPart")
    threading.Timer(1.0, lambda: moto.release("s3:UploadPart")).start()
    artifacts.upload(s3, BUCKET, package, ACCOUNT)
    assert " MB of 18 MB sent." in capsys.readouterr().out
    monkeypatch.setattr(prompts, "interactive", lambda: False)
    other = package.with_name("relay-broker.zip")
    other.write_bytes(os.urandom(SIZE))
    artifacts.upload(s3, BUCKET, other, ACCOUNT, name="relay-broker")
    assert capsys.readouterr().out.strip() == "Uploading the token function's package, 18 MB."


def make_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("relay_api/handler.py", "def handler(event, context): ...\n")
    return path


def lam() -> Any:
    return boto3.client(
        "lambda", region_name=REGION, aws_access_key_id="x", aws_secret_access_key="x"
    )


def located(tmp: Path) -> Location:
    return check_package(make_zip(tmp / "relay-api.zip"), "state", "artifacts/relay-api-1.zip", "7")


def stub_the_deploy(stub: Stubber, where: Location, taken: str) -> None:
    stub.add_response("get_alias", {"FunctionVersion": "2", "RevisionId": "a"})
    stub.add_response("get_function_configuration", {"Handler": "relay_api.handler.handler"})
    stub.add_response(
        "update_function_code",
        {"CodeSha256": taken},
        {
            "FunctionName": "relay-api",
            "S3Bucket": "state",
            "S3Key": "artifacts/relay-api-1.zip",
            "S3ObjectVersion": "7",
        },
    )


def test_the_location_is_passed_to_lambda_and_a_version_is_published_from_it(
    tmp_path: Path,
) -> None:
    client = lam()
    where = located(tmp_path)
    with Stubber(client) as stub:
        stub_the_deploy(stub, where, where.sha)
        stub.add_response(
            "get_function_configuration",
            {"LastUpdateStatus": "Successful", "CodeSha256": where.sha},
        )
        stub.add_response(
            "publish_version",
            {"Version": "3"},
            {"FunctionName": "relay-api", "CodeSha256": where.sha},
        )
        stub.add_response("update_alias", {"RevisionId": "b"})
        message = deploy(client, "relay-api", "live", where, None, wait=1, poll=0)
        stub.assert_no_pending_responses()
    assert "version 3" in message


def test_a_package_whose_code_hashes_differently_is_never_published(tmp_path: Path) -> None:
    client = lam()
    where = located(tmp_path)
    with Stubber(client) as stub:
        stub_the_deploy(stub, where, "some-other-hash")
        with pytest.raises(DeployError) as error:
            deploy(client, "relay-api", "live", where, None, wait=1, poll=0)
        stub.assert_no_pending_responses()
    text = str(error.value)
    assert "s3://state/artifacts/relay-api-1.zip (version 7)" in text
    assert "some-other-hash" in text
    assert "nothing was published and the alias was not moved" in text


def test_the_brokers_package_is_still_kept_off_another_function(tmp_path: Path) -> None:
    client = lam()
    where = check_package(make_zip(tmp_path / "relay-api.zip"), "state", "k", "1")
    with Stubber(client) as stub:
        stub.add_response("get_alias", {"FunctionVersion": "2", "RevisionId": "a"})
        stub.add_response("get_function_configuration", {"Handler": "relay_broker.handler.handle"})
        with pytest.raises(Exception, match=r"holds no relay_broker/handler\.py"):
            deploy(client, "relay-github-token", "live", where, None, wait=1, poll=0)


def test_a_failed_move_reads_as_a_sentence_without_a_double_full_stop_or_botocore_text() -> None:
    closed = ConnectionClosedError(endpoint_url="http://x/2015-03-31/functions/f/code")
    assert lambdas._plain(closed) == (
        "the connection to AWS closed or timed out before it answered"
    )
    assert lambdas._plain(DeployError("the code update failed: Creating.")) == (
        "the code update failed: Creating"
    )


def survey_of(*pairs: tuple[str, str, bool]) -> Any:
    items = tuple(
        SimpleNamespace(part=SimpleNamespace(package=package, resource=name), current=current)
        for name, package, current in pairs
    )
    return SimpleNamespace(functions=items)


def run_upload(monkeypatch: pytest.MonkeyPatch, before: Any, plan: Plan) -> list[str]:
    sent: list[str] = []

    def fake(s3: Any, bucket: str, package: Path, account: str, *, name: str) -> tuple[str, str]:
        sent.append(name)
        return f"artifacts/{name}.zip", "1"

    monkeypatch.setattr(artifacts, "upload", fake)
    connection = SimpleNamespace(client=lambda *a, **k: object())
    run = SimpleNamespace(connection=connection, bucket="b", account="1")
    paths = {API: Path("a"), BROKER: Path("b")}
    update._upload(run, paths, before, plan)  # type: ignore[arg-type]
    return sent


def test_one_upload_serves_the_three_functions_that_share_a_package_and_only_needed_ones_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    three = survey_of(
        ("broker", BROKER, True),
        ("lifecycle", API, False),
        ("notify", API, False),
        ("api", API, False),
    )
    assert run_upload(monkeypatch, three, Plan({}, {})) == ["relay-api"]
    token = survey_of(("broker", BROKER, False), ("api", API, True))
    assert run_upload(monkeypatch, token, Plan({}, {})) == ["relay-broker"]
    nothing = survey_of(("broker", BROKER, True), ("api", API, True))
    assert run_upload(monkeypatch, nothing, Plan({}, {})) == []
    plan = Plan({"aws_x.y": ("update",)}, {"aws_x.y": "aws_x"}, {}, {})
    assert sorted(run_upload(monkeypatch, nothing, plan)) == ["relay-api", "relay-broker"]

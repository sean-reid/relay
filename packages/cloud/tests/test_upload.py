"""How the packages reach the functions: in parts to the state bucket first, then by S3 location.

The stand-in refuses a package sent in the request above 4 MB for the owner's profile, closing the
connection as AWS did, so a package sent that way cannot come back unnoticed."""

import hashlib
import os
import signal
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
from deploy_dashboard import InputError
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


def botocore_client(moto: Moto, *, read_timeout: int, attempts: int) -> Any:
    from botocore.config import Config

    return boto3.session.Session(
        aws_access_key_id="owner", aws_secret_access_key="owner", region_name=REGION
    ).client(
        "s3",
        endpoint_url=moto.endpoint,
        config=Config(
            read_timeout=read_timeout,
            retries={"max_attempts": attempts, "mode": "standard"},
            s3={"addressing_style": "path"},
        ),
    )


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


def quick_client(moto: Moto) -> Any:
    """The patient client with its waits cut to seconds, so a held part ends in a test's time."""
    return Connection("stand-in", REGION, StandIn(moto.endpoint))._make(
        "s3", boto3.session.Session(region_name=REGION), False, False
    )


def test_ctrl_c_is_heard_at_once_and_the_upload_is_aborted_with_no_function_changed(
    stand_in: tuple[Moto, Any],
    package: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The transfer waits for the parts in flight, which on a stalled line can be minutes: held
    here until three seconds in, the line is heard at one and a half."""
    moto, _ = stand_in
    s3 = botocore_client(moto, read_timeout=2, attempts=1)
    heard: list[float] = []
    say = prompts.say
    began = time.monotonic()

    def noting(text: str = "") -> None:
        if text.startswith("Stopping"):
            heard.append(time.monotonic() - began)
        say(text)

    monkeypatch.setattr(prompts, "say", noting)
    main = threading.main_thread().ident or 0

    def press() -> None:
        """A real SIGINT to the main thread, as the terminal sends, which wakes its wait."""
        signal.pthread_kill(main, signal.SIGINT)

    moto.hold("s3:UploadPart")
    timers = [
        threading.Timer(1.5, press),
        threading.Timer(3.0, lambda: moto.release("s3:UploadPart")),
    ]
    for timer in timers:
        timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            artifacts.upload(s3, BUCKET, package, ACCOUNT)
    finally:
        for timer in timers:
            timer.cancel()
        moto.release("s3:UploadPart")
    assert heard, "the line was never said"
    assert heard[0] < 2.5, heard
    out = capsys.readouterr().out
    assert "Stopping the upload of the API package. No function was changed." in out
    assert moto.client("s3").list_multipart_uploads(Bucket=BUCKET).get("Uploads", []) == []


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


def test_an_exact_multiple_of_the_part_size_goes_up_whole(
    stand_in: tuple[Moto, Any], tmp_path: Path
) -> None:
    moto, s3 = stand_in
    for size, count in ((artifacts.PART_BYTES, 1), (2 * artifacts.PART_BYTES, 2)):
        moto.forget_calls()
        path = tmp_path / f"p{size}.zip"
        path.write_bytes(os.urandom(size))
        key, _ = artifacts.upload(s3, BUCKET, path, ACCOUNT, name=f"relay-api{size}")
        assert parts(moto) == dict.fromkeys(range(1, count + 1), 1)
        body = moto.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read()
        assert body == path.read_bytes()


def test_a_read_error_after_the_hash_ends_in_a_plain_message_and_leaves_no_object(
    stand_in: tuple[Moto, Any], package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, s3 = stand_in
    hashed = artifacts._hash

    def then_unreadable(path: Path) -> str:
        found = hashed(path)
        path.chmod(0)
        return found

    monkeypatch.setattr(artifacts, "_hash", then_unreadable)
    try:
        with pytest.raises(CloudError) as error:
            artifacts.upload(s3, BUCKET, package, ACCOUNT)
    finally:
        package.chmod(0o600)
    assert "(the package file could not be read). No function was changed." in str(error.value)
    assert moto.client("s3").list_objects_v2(Bucket=BUCKET).get("Contents", []) == []
    assert moto.client("s3").list_multipart_uploads(Bucket=BUCKET).get("Uploads", []) == []


def test_a_file_that_changes_while_it_goes_up_is_not_used(
    stand_in: tuple[Moto, Any], package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, s3 = stand_in
    hashed = artifacts._hash

    def then_changed(path: Path) -> str:
        found = hashed(path)
        with path.open("ab") as handle:
            handle.write(b"x")
        return found

    monkeypatch.setattr(artifacts, "_hash", then_changed)
    with pytest.raises(CloudError, match="changed on disk while I uploaded it"):
        artifacts.upload(s3, BUCKET, package, ACCOUNT)


def key_of(package: Path) -> str:
    return f"artifacts/relay-api-{artifacts._hash(package)[:12]}.zip"


def test_a_bad_object_with_the_right_key_is_replaced_and_a_matching_one_is_kept(
    stand_in: tuple[Moto, Any], package: Path
) -> None:
    moto, s3 = stand_in
    direct = moto.client("s3")
    key = key_of(package)
    wrong_size = direct.put_object(Bucket=BUCKET, Key=key, Body=b"short")["VersionId"]
    made = artifacts.upload(s3, BUCKET, package, ACCOUNT)[1]
    assert made != wrong_size
    assert direct.get_object(Bucket=BUCKET, Key=key)["Body"].read() == package.read_bytes()
    other_hash = direct.put_object(
        Bucket=BUCKET, Key=key, Body=os.urandom(SIZE), Metadata={"sha256": "0" * 64}
    )["VersionId"]
    healed = artifacts.upload(s3, BUCKET, package, ACCOUNT)[1]
    assert healed not in (wrong_size, made, other_hash)
    assert artifacts.upload(s3, BUCKET, package, ACCOUNT)[1] == healed
    plain = direct.put_object(Bucket=BUCKET, Key=key, Body=package.read_bytes())["VersionId"]
    assert artifacts.upload(s3, BUCKET, package, ACCOUNT)[1] == plain


def test_the_version_lambda_took_wrong_code_from_is_deleted_so_the_next_run_uploads_again(
    stand_in: tuple[Moto, Any], package: Path
) -> None:
    moto, s3 = stand_in
    key, version = artifacts.upload(s3, BUCKET, package, ACCOUNT)
    connection = SimpleNamespace(client=lambda *a, **k: moto.client("s3"))
    lambdas._drop_object(connection, (BUCKET, key, version))  # type: ignore[arg-type]
    again = artifacts.upload(s3, BUCKET, package, ACCOUNT)
    assert again[1] != version


def api_zip(path: Path, *names: str) -> Location:
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, "x\n")
    return check_package(path, "state", "k", "1")


def refuses(function: str, handler: str, where: Location) -> str:
    client = lam()
    with Stubber(client) as stub:
        stub.add_response("get_alias", {"FunctionVersion": "2", "RevisionId": "a"})
        stub.add_response("get_function_configuration", {"Handler": handler})
        with pytest.raises(InputError) as error:
            deploy(client, function, "live", where, None, wait=1, poll=0)
    return str(error.value)


def test_each_package_is_refused_by_the_other_kind_of_function_with_the_exact_error(
    tmp_path: Path,
) -> None:
    api = api_zip(tmp_path / "a.zip", "relay_api/handler.py")
    broker = api_zip(tmp_path / "b.zip", "relay_broker/handler.py")
    both = api_zip(tmp_path / "c.zip", "relay_api/handler.py", "relay_broker/handler.py")
    assert refuses("relay-github-token", "relay_broker.handler.handle", api) == (
        "relay-github-token runs relay_broker.handler.handle but the zip holds no "
        "relay_broker/handler.py; not deployed"
    )
    assert refuses("relay-api", "relay_api.handler.handler", broker) == (
        "relay-api runs relay_api.handler.handler but the zip holds no relay_api/handler.py; "
        "not deployed"
    )
    assert refuses("relay-api", "relay_api.handler.handler", both) == (
        "the zip and relay-api are not the same package; not deployed"
    )


def test_a_package_a_function_no_longer_needs_when_uploads_were_made_is_uploaded_when_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    def fake(s3: Any, bucket: str, package: Path, account: str, *, name: str) -> tuple[str, str]:
        sent.append(name)
        return f"artifacts/{name}.zip", "9"

    monkeypatch.setattr(artifacts, "upload", fake)
    run = SimpleNamespace(
        connection=SimpleNamespace(client=lambda *a, **k: object()), bucket="b", account="1"
    )
    uploads = {API: ("artifacts/relay-api.zip", "1")}
    packages = {API: Path("a"), BROKER: Path("b")}
    assert update._where(run, packages, uploads, API) == ("b", "artifacts/relay-api.zip", "1")  # type: ignore[arg-type]
    assert update._where(run, packages, uploads, BROKER) == ("b", "artifacts/relay-broker.zip", "9")  # type: ignore[arg-type]
    assert sent == ["relay-broker"]


def test_credentials_and_other_errors_get_their_own_words() -> None:
    from botocore.exceptions import ClientError, NoCredentialsError, ParamValidationError

    expired = ClientError({"Error": {"Code": "ExpiredToken"}}, "UpdateFunctionCode")
    assert lambdas._plain(expired) == "AWS answered ExpiredToken"
    assert lambdas._plain(NoCredentialsError()) == (
        "your AWS credentials are missing or expired, so sign in again"
    )
    assert lambdas._plain(ParamValidationError(report="x")) == (
        "the AWS client stopped with ParamValidationError"
    )

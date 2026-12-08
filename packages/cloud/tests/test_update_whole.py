"""`update` against the stand-in, on an install made by an older commit's own `up`.

The tests run in order and share one install. The earlier commit is cloned beside this checkout
and runs its own code, so its functions hold its own packages. After every test that changes the
install, `rewind` puts the older packages, release and dashboard back, which are real versions the
install still holds."""

import dataclasses
import json
import os
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from github_stand_in import shared_github
from health_stand_in import Health
from older_commit import clone_at, git

from aws_sandbox import REGION, Sandbox, make_sandbox
from bundle_fixture import REFERENCE
from relay_cloud import bucket, build, lambdas
from relay_cloud.checkout import find
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from stand_in_world import (
    ACCOUNT,
    Moto,
    Released,
    Result,
    Terminal,
    require_programs,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu

BASE = os.environ.get("RELAY_UPDATE_BASE", "f8c20006a64a88506c8ab542746252be002ce291")
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
UP_ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "7",
]
ARGS = ["--profile", "stand-in", "--region", REGION]
TOKEN, LIFECYCLE, NOTIFY, API = (
    "relay-github-token",
    "relay-lifecycle",
    "relay-notify",
    "relay-api",
)
ORDER = (TOKEN, LIFECYCLE, NOTIFY, API)
RELEASE = "/relay/host/release"
STALE_PAGE = b"<html>an older dashboard</html>"


@dataclasses.dataclass
class Installed:
    moto: Moto
    sandbox: Sandbox
    health: Health
    root: Path
    head: str
    base: str
    old: dict[str, str]
    new: dict[str, str]
    clone: Path


def live(moto: Moto) -> dict[str, dict[str, str]]:
    lam = moto.client("lambda")
    found = {}
    for name in ORDER:
        alias = lam.get_alias(FunctionName=name, Name="live")["FunctionVersion"]
        sha = lam.get_function_configuration(FunctionName=name, Qualifier="live")["CodeSha256"]
        found[name] = {"version": alias, "sha": sha}
    return found


def versions(moto: Moto) -> dict[str, str]:
    return {name: item["version"] for name, item in live(moto).items()}


def release_parameter(moto: Moto) -> str:
    return str(moto.client("ssm").get_parameter(Name=RELEASE)["Parameter"]["Value"])


def settings_file(moto: Moto) -> dict[str, Any]:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"]
    return dict(json.loads(body.read()))


def dashboard_bucket(moto: Moto) -> str:
    names = [b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]]
    return str(next(n for n in names if n.startswith("relay-dashboard-")))


def index_page(moto: Moto) -> bytes:
    body = moto.client("s3").get_object(Bucket=dashboard_bucket(moto), Key="index.html")["Body"]
    return bytes(body.read())


def lifecycle_topic(moto: Moto, qualifier: str | None = None) -> str:
    lam = moto.client("lambda")
    options = {"Qualifier": qualifier} if qualifier else {}
    config = lam.get_function_configuration(FunctionName=LIFECYCLE, **options)
    return str(config["Environment"]["Variables"]["RELAY_TOPIC_ARN"])


def rewind(i: Installed) -> None:
    """The install as the older commit made it: its packages, its release, its settings file and
    its dashboard, and a setting that drifted, which the plan puts right."""
    moto = i.moto
    lam = moto.client("lambda")
    for name, version in i.old.items():
        lam.update_alias(FunctionName=name, Name="live", FunctionVersion=version)
    moto.client("ssm").put_parameter(Name=RELEASE, Value=i.base, Type="String", Overwrite=True)
    s3 = moto.client("s3")
    stored = settings_file(moto) | {"worker_release": i.base}
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/platform.json", Body=json.dumps(stored))
    s3.put_object(Bucket=dashboard_bucket(moto), Key="index.html", Body=STALE_PAGE)
    config = lam.get_function_configuration(FunctionName=LIFECYCLE)
    variables = config["Environment"]["Variables"] | {"RELAY_TOPIC_ARN": "arn:aws:sns:drifted"}
    lam.update_function_configuration(FunctionName=LIFECYCLE, Environment={"Variables": variables})


@pytest.fixture(scope="module")
def installed(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Installed]:
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("update") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    health = Health()
    sandbox.env["RELAY_TEST_HEALTH"] = health.url
    root = find()
    released = clone_at(root, tmp_path_factory.mktemp("base") / "relay", BASE)
    made = run_with_yes(sandbox, UP_ARGS, released=released)
    assert made.code == 0, made.output[-4000:]
    old = versions(stand_in_server)
    packages = {
        TOKEN: build.package_broker(root, os.environ, reuse=True),
        LIFECYCLE: build.package_api(root, os.environ, reuse=True),
    }
    new = {name: lambdas.package_sha(path) for name, path in packages.items()}
    new[NOTIFY] = new[API] = new[LIFECYCLE]
    ahead = tmp_path_factory.mktemp("ahead") / "relay"
    head = git(root, "rev-parse", "HEAD")
    stand_in_server.client("ec2").stop_instances(InstanceIds=[machine_id(stand_in_server)])
    yield Installed(stand_in_server, sandbox, health, root, head, BASE, old, new, ahead)
    health.stop()


def update(
    i: Installed,
    *flags: str,
    stop: str | None = None,
    answer: str = "yes",
    released: Released | None = None,
) -> Result:
    return run_with_yes(
        i.sandbox, [*ARGS, *flags], stop, answer, released=released, command="update"
    )


def refused(i: Installed, text: str, *flags: str, released: Released | None = None) -> Result:
    """A run that stops before the screen and writes nothing to the stand-in."""
    mark = len(i.moto.writes())
    done = update(i, *flags, released=released)
    assert done.code == 1, done.output[-3000:]
    assert text in done.output, done.output[-3000:]
    assert "Type yes" not in done.output
    written = i.moto.writes()[mark:]
    assert written == [], written
    return done


def test_the_install_runs_the_older_commits_packages(installed: Installed) -> None:
    assert release_parameter(installed.moto) == BASE
    assert installed.base != installed.head
    assert [record(installed.moto, name) for name in ORDER] == [None] * 4
    now = live(installed.moto)
    for name in ORDER:
        assert now[name]["sha"] != installed.new[name], name


def test_an_install_that_is_not_there_is_refused(installed: Installed) -> None:
    refused(installed, "Nothing here was set up by relay-cloud up", "--name-prefix", "other")


def test_a_commit_that_is_not_on_main_is_refused_with_nothing_written(installed: Installed) -> None:
    github = shared_github()
    github.answers[installed.head] = "ahead"
    try:
        refused(installed, "is not on sean-reid/relay main")
    finally:
        github.answers.pop(installed.head)
    assert release_parameter(installed.moto) == BASE


def test_an_unknown_installed_commit_is_refused_until_allowed(installed: Installed) -> None:
    ssm = installed.moto.client("ssm")
    ssm.put_parameter(Name=RELEASE, Value="0" * 40, Type="String", Overwrite=True)
    try:
        done = refused(installed, "which this checkout does not hold")
        assert "uv run relay-cloud update --allow-older" in done.output
    finally:
        ssm.put_parameter(Name=RELEASE, Value=installed.base, Type="String", Overwrite=True)


def test_an_older_commit_than_the_installed_one_is_refused_until_allowed(
    installed: Installed, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The install runs this checkout's commit, and the command is run from a checkout whose
    commit is the one before it."""
    ssm = installed.moto.client("ssm")
    earlier = git(installed.root, "rev-parse", "HEAD~1")
    clone = tmp_path_factory.mktemp("earlier") / "relay"
    released = clone_at(installed.root, clone, installed.head)
    git(clone, "reset", "-q", "--soft", earlier)
    ssm.put_parameter(Name=RELEASE, Value=installed.head, Type="String", Overwrite=True)
    try:
        done = refused(installed, "older than", released=released)
        assert f"which is older than {installed.head[:12]}" in done.output
        assert "uv run relay-cloud update --allow-older" in done.output
    finally:
        ssm.put_parameter(Name=RELEASE, Value=installed.base, Type="String", Overwrite=True)


def test_a_removal_in_progress_is_refused(installed: Installed) -> None:
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/removing.json", Body=b"{}")
    try:
        done = refused(installed, "A removal of this install is half done.")
        assert "I don't update an install being removed." in done.output
    finally:
        s3.delete_object(Bucket=STATE_BUCKET, Key="settings/removing.json")


def test_settings_that_another_command_wrote_are_refused(installed: Installed) -> None:
    s3 = installed.moto.client("s3")
    stored = settings_file(installed.moto)
    s3.put_object(
        Bucket=STATE_BUCKET,
        Key="settings/platform.json",
        Body=json.dumps(stored | {"created_by": "someone else"}),
    )
    try:
        refused(installed, "Nothing here was set up by relay-cloud up")
    finally:
        s3.put_object(Bucket=STATE_BUCKET, Key="settings/platform.json", Body=json.dumps(stored))


def test_a_plan_that_deletes_something_is_refused_with_nothing_written(
    installed: Installed,
) -> None:
    s3 = installed.moto.client("s3")
    key = "platform/terraform.tfstate"
    original = s3.get_object(Bucket=STATE_BUCKET, Key=key)["Body"].read()
    document = json.loads(original)
    document["resources"].append(
        {
            "mode": "managed",
            "type": "random_id",
            "name": "left_over",
            "provider": 'provider["registry.opentofu.org/hashicorp/random"]',
            "instances": [
                {
                    "schema_version": 0,
                    "attributes": {
                        "b64_std": "AAAAAA==",
                        "b64_url": "AAAAAA",
                        "byte_length": 4,
                        "dec": "0",
                        "hex": "00000000",
                        "id": "AAAAAA",
                        "keepers": None,
                        "prefix": None,
                    },
                    "sensitive_attributes": [],
                }
            ],
        }
    )
    document["serial"] += 1
    s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=json.dumps(document).encode())
    try:
        done = refused(installed, "would delete or replace 1 resource(s): random_id.left_over")
        assert "I never do that. I changed nothing." in done.output
    finally:
        s3.put_object(Bucket=STATE_BUCKET, Key=key, Body=original)


def test_the_screen_lists_every_change_and_a_no_changes_nothing(installed: Installed) -> None:
    rewind(installed)
    mark = len(installed.moto.writes())
    declined = update(installed, answer="no")
    assert declined.code == 1, declined.output[-3000:]
    assert "You didn't type yes, so I changed nothing." in declined.output
    assert installed.moto.writes()[mark:] == []
    assert versions(installed.moto) == installed.old
    assert release_parameter(installed.moto) == BASE
    screen = declined.output.replace("\r", "")
    assert f"I will bring this install to commit {installed.head[:12]} of main." in screen
    assert "Infrastructure      2 to update, 0 to create, 0 to delete" in screen
    assert "aws_lambda_function.lifecycle[0] (environment)" in screen
    for label in ("Token function", "Lifecycle function", "Notify function", "API"):
        assert f"  {label}" in screen
    assert (
        f"Worker release      {installed.base[:12]} -> {installed.head[:12]}, from its next start"
        in screen
    )
    assert "Dashboard           1 file" in screen
    assert (
        "The worker isn't started, and your keys, GitHub App and settings stay as they are."
        in screen
    )
    assert "This adds no monthly cost." in screen
    positions = [
        screen.index(f"  {label:<20}")
        for label in (
            "Token function",
            "Lifecycle function",
            "Notify function",
            "Worker release",
            "API",
        )
    ]
    assert positions == sorted(positions)
    assert screen.index("Dashboard           1 file") > positions[-1]
    for gone in ("MB", "version 1", "proves", "just before the API"):
        assert gone not in screen


def test_without_a_terminal_it_changes_nothing(installed: Installed) -> None:
    mark = len(installed.moto.writes())
    done = run_without_terminal(installed.sandbox, ARGS, command="update")
    assert done.code == 1, done.output[-3000:]
    assert "There is no terminal to type yes in" in done.output
    assert installed.moto.writes()[mark:] == []


def settled(i: Installed, expected: dict[str, bool]) -> None:
    """Which functions serve this commit's package: the older version where false."""
    now = live(i.moto)
    for name, is_new in expected.items():
        assert (now[name]["sha"] == i.new[name]) is is_new, (name, now[name])
        assert (now[name]["version"] != i.old[name]) is is_new, (name, now[name])


def machine_untouched(i: Installed, mark: int) -> None:
    called = [call["action"] for call in i.moto.calls()[mark:]]
    for action in ("StartInstances", "StopInstances", "RunInstances", "TerminateInstances"):
        assert f"ec2:{action}" not in called, action
    for action in ("ModifyInstanceAttribute", "ModifyVolume", "AttachVolume", "DetachVolume"):
        assert f"ec2:{action}" not in called, action


def test_a_bad_api_is_rolled_back_and_the_report_says_what_runs_where(installed: Installed) -> None:
    rewind(installed)
    installed.health.status = 500
    try:
        done = update(installed)
    finally:
        installed.health.status = 200
    assert done.code == 1, done.output[-4000:]
    out = done.output.replace("\r", "")
    settled(installed, {TOKEN: True, LIFECYCLE: False, NOTIFY: False, API: False})
    assert "was rejected (HTTP 500)" in out
    assert "I moved them back" in out
    assert "The token function stays on its new version, since it passed its check." in out
    assert f"  Token function      at {installed.head[:12]}" in out
    assert "  API                 BEHIND" in out
    assert "  Lifecycle function  BEHIND" in out
    assert "  Worker release      BEHIND" in out
    assert release_parameter(installed.moto) == BASE
    assert index_page(installed.moto) == STALE_PAGE
    done = update(installed)
    assert done.code == 0, done.output[-4000:]
    settled(installed, dict.fromkeys(ORDER, True))
    assert release_parameter(installed.moto) == installed.head


def test_a_bad_token_function_is_rolled_back_before_anything_else_moves(
    installed: Installed,
) -> None:
    rewind(installed)
    installed.moto.set_answer(TOKEN, json.dumps({"refused": "internal_error"}))
    try:
        done = update(installed)
    finally:
        installed.moto.set_answer(TOKEN, None)
    assert done.code == 1, done.output[-4000:]
    out = done.output.replace("\r", "")
    settled(installed, dict.fromkeys(ORDER, False))
    assert f"{TOKEN} failed its check on the new package" in out
    assert 'it answered {"refused": "internal_error"}' in out
    assert f"I moved its live alias back to version {installed.old[TOKEN]}." in out
    assert "  Token function      BEHIND" in out
    assert release_parameter(installed.moto) == BASE
    done = update(installed)
    assert done.code == 0, done.output[-4000:]
    settled(installed, dict.fromkeys(ORDER, True))


def test_a_full_update_moves_every_part_to_one_commit(installed: Installed) -> None:
    rewind(installed)
    moto = installed.moto
    asked, mark = installed.health.asked, len(moto.calls())
    before = moto.client("ec2").describe_instances()["Reservations"][0]["Instances"][0]
    done = update(installed)
    assert done.code == 0, done.output[-4000:]
    out = done.output.replace("\r", "")
    settled(installed, dict.fromkeys(ORDER, True))
    assert release_parameter(moto) == installed.head
    assert settings_file(moto)["worker_release"] == installed.head
    assert settings_file(moto)["owner_email"] == "owner@example.com"
    assert settings_file(moto)["month_limit_usd"] == "7"
    assert index_page(moto) != STALE_PAGE
    assert lifecycle_topic(moto) != "arn:aws:sns:drifted"
    assert lifecycle_topic(moto, "live") != "arn:aws:sns:drifted"
    assert installed.health.asked > asked
    after = moto.client("ec2").describe_instances()["Reservations"][0]["Instances"][0]
    assert (after["InstanceId"], after["State"]["Name"], after["LaunchTime"]) == (
        before["InstanceId"],
        before["State"]["Name"],
        before["LaunchTime"],
    )
    machine_untouched(installed, mark)
    order = [
        out.index(text)
        for text in (
            f"Token function moved to {installed.head[:12]}.",
            f"Lifecycle function moved to {installed.head[:12]}.",
            f"Notify function moved to {installed.head[:12]}.",
            f"Worker release set to {installed.head[:12]}.",
            f"API moved to {installed.head[:12]}.",
            "Dashboard: 1 uploaded",
        )
    ]
    assert order == sorted(order)
    assert "BEHIND" not in out
    assert [record(moto, name) for name in ORDER] == [installed.head] * 4
    assert f"Everything is at {installed.head[:12]}, except that the worker machine" in out


def test_a_second_run_has_nothing_to_do_and_writes_nothing(installed: Installed) -> None:
    mark = len(installed.moto.writes())
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    assert f"Nothing to change: every part is already at {installed.head[:12]}." in done.output
    assert "Type yes" not in done.output
    assert installed.moto.writes()[mark:] == []


def test_a_current_function_that_the_file_does_not_know_is_noted_without_a_yes(
    installed: Installed,
) -> None:
    moto = installed.moto
    assert update(installed).code == 0
    moto.client("s3").delete_object(Bucket=STATE_BUCKET, Key="settings/commits.json")
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    assert "I noted in settings/commits.json that this code is commit" in done.output
    assert f"Nothing to change: every part is already at {installed.head[:12]}." in done.output
    assert "Type yes" not in done.output
    assert [record(moto, name) for name in ORDER] == [installed.head] * 4


def test_a_run_cut_after_each_step_is_finished_by_the_next(installed: Installed) -> None:
    rewind(installed)
    moto = installed.moto
    old = dict.fromkeys(ORDER, False)
    steps = ("infra", "broker", "lifecycle", "notify", "worker", "api", "dashboard", "settings")
    for done_steps, step in enumerate(steps):
        cut = update(installed, stop=step)
        assert cut.code == 3, (step, cut.output[-3000:])
        moved = dict(zip(ORDER, [done_steps >= n for n in (1, 2, 3, 5)], strict=True))
        settled(installed, old | moved)
        assert (index_page(moto) != STALE_PAGE) is (done_steps >= 6), step
        assert (release_parameter(moto) == installed.head) is (done_steps >= 4), step
        assert (settings_file(moto)["worker_release"] == installed.head) is (done_steps >= 7), step
        assert lifecycle_topic(moto) != "arn:aws:sns:drifted", step
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    assert "Nothing to change" in done.output


FIRST_API = "abba392d46eb863c4588657a5e827b3b53d823ca"
WORKER_AT = "0639bc59afee0e518abecaf5c71acd3136facef4"
REFUSED = "Extra inputs are not permitted"


def record(moto: Moto, name: str) -> str | None:
    """The commit the file in the state bucket gives for the code the function's live alias
    serves, None when the code is not in it."""
    try:
        body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="settings/commits.json")[
            "Body"
        ]
    except ClientError:
        return None
    known = {e["sha"]: e["commit"] for e in json.loads(body.read())["entries"]}
    return known.get(live(moto)[name]["sha"])


def validates_pull_title(package: Path, work: Path) -> str:
    """Runs the package's own relay_domain on a manifest that carries pull_title and returns what
    it says: empty when it accepts, the error when it does not."""
    with zipfile.ZipFile(package) as archive:
        names = [n for n in archive.namelist() if n.startswith("relay_domain/")]
        archive.extractall(work / "code", names)
    shown = RunManifest.model_validate(load_yaml((REFERENCE / "run.yaml").read_text())).model_dump(
        mode="json"
    )
    (work / "manifest.json").write_text(json.dumps(shown | {"pull_title": "feat: a title"}))
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from relay_domain.manifest import RunManifest\n"
        "RunManifest.model_validate_json(open(sys.argv[2]).read())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(work / "code"), str(work / "manifest.json")],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    return "" if done.returncode == 0 else done.stderr


def machine_id(moto: Moto) -> str:
    found = moto.client("ec2").describe_instances()["Reservations"][0]["Instances"][0]
    return str(found["InstanceId"])


def put_api_package(moto: Moto, package: Path) -> None:
    lam = moto.client("lambda")
    lam.update_function_code(FunctionName=API, ZipFile=package.read_bytes())
    version = lam.publish_version(FunctionName=API)["Version"]
    lam.update_alias(FunctionName=API, Name="live", FunctionVersion=version)


@pytest.fixture(scope="module")
def first_api(installed: Installed, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The API package of a commit from before pull_title existed."""
    clone = tmp_path_factory.mktemp("first") / "relay"
    clone_at(installed.root, clone, FIRST_API)
    subprocess.run(
        [str(clone / "scripts" / "package-api.sh")], check=True, capture_output=True, timeout=900
    )
    return clone / "dist" / "relay-api.zip"


def test_a_mixed_install_with_a_stopped_worker_ends_at_one_commit(
    installed: Installed, first_api: Path, tmp_path: Path
) -> None:
    """The API runs a package that refuses a manifest field the worker and the token function
    already know, the lifecycle and notify functions run an older commit's, and the worker
    machine is stopped."""
    rewind(installed)
    moto = installed.moto
    put_api_package(moto, first_api)
    moto.client("ssm").put_parameter(Name=RELEASE, Value=WORKER_AT, Type="String", Overwrite=True)
    moto.client("ec2").stop_instances(InstanceIds=[machine_id(moto)])
    current = installed.root / "dist" / "relay-api.zip"
    assert REFUSED in validates_pull_title(first_api, tmp_path / "before")
    assert validates_pull_title(current, tmp_path / "now") == ""
    assert lambdas.package_sha(first_api) == live(moto)[API]["sha"]
    mark = len(moto.calls())
    done = update(installed)
    print(done.output)
    assert done.code == 0, done.output[-4000:]
    assert f"Worker release      {WORKER_AT[:12]} -> {installed.head[:12]}" in done.output
    settled(installed, dict.fromkeys(ORDER, True))
    assert lambdas.package_sha(current) == live(moto)[API]["sha"]
    assert release_parameter(moto) == installed.head
    state = moto.client("ec2").describe_instances()["Reservations"][0]["Instances"][0]
    assert state["State"]["Name"] == "stopped"
    machine_untouched(installed, mark)
    for name in ORDER:
        assert record(moto, name) == installed.head


def test_up_does_not_say_nothing_to_change_when_the_api_runs_another_commit(
    installed: Installed, first_api: Path
) -> None:
    moto = installed.moto
    assert update(installed).code == 0
    before = live(moto)[API]["version"]
    put_api_package(moto, first_api)
    mark = len(moto.writes())
    done = run_with_yes(installed.sandbox, UP_ARGS)
    assert done.code == 1, done.output[-3000:]
    assert "Nothing to change" not in done.output
    assert "API runs another commit than" in done.output
    assert "Run `uv run relay-cloud update` to bring every part to it." in done.output
    assert moto.writes()[mark:] == []
    moto.client("lambda").update_alias(FunctionName=API, Name="live", FunctionVersion=before)
    again = run_with_yes(installed.sandbox, UP_ARGS)
    assert again.code == 0, again.output[-3000:]
    assert "Nothing to change" in again.output


def test_a_running_worker_is_refused_with_nothing_written(installed: Installed) -> None:
    rewind(installed)
    ec2 = installed.moto.client("ec2")
    ec2.start_instances(InstanceIds=[machine_id(installed.moto)])
    try:
        done = refused(installed, "is running. It takes a new release only when it next starts")
        assert "Try again once it has stopped" in done.output
        assert "uv run relay-cloud status" in done.output
    finally:
        ec2.stop_instances(InstanceIds=[machine_id(installed.moto)])


def test_going_back_is_said_on_the_screen_when_it_is_allowed(
    installed: Installed, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The install runs this checkout's commit, and the command is run from one before it."""
    rewind(installed)
    ssm = installed.moto.client("ssm")
    earlier = git(installed.root, "rev-parse", "HEAD~1")
    clone = tmp_path_factory.mktemp("back") / "relay"
    released = clone_at(installed.root, clone, installed.head)
    git(clone, "reset", "-q", "--soft", earlier)
    ssm.put_parameter(Name=RELEASE, Value=installed.head, Type="String", Overwrite=True)
    try:
        done = update(installed, "--allow-older", answer="no", released=released)
    finally:
        ssm.put_parameter(Name=RELEASE, Value=installed.base, Type="String", Overwrite=True)
    screen = done.output.replace("\r", "")
    assert (
        f"Going back, because you passed --allow-older: the worker release from "
        f"{installed.head[:12]}. Older code may not read what newer code wrote."
    ) in screen


def test_a_commit_this_checkout_lacks_is_not_called_going_back_on_the_screen(
    installed: Installed,
) -> None:
    rewind(installed)
    ssm = installed.moto.client("ssm")
    ssm.put_parameter(Name=RELEASE, Value="0" * 40, Type="String", Overwrite=True)
    try:
        done = update(installed, "--allow-older", answer="no")
    finally:
        ssm.put_parameter(Name=RELEASE, Value=installed.base, Type="String", Overwrite=True)
    screen = done.output.replace("\r", "")
    assert "Going back" not in screen
    assert (
        "This checkout does not hold 000000000000, which the worker release runs, so I can't "
        "tell whether this goes back. --allow-older moves it anyway."
    ) in screen


def test_a_function_whose_code_was_not_recorded_says_so_before_the_yes(
    installed: Installed,
) -> None:
    rewind(installed)
    done = update(installed, answer="no")
    assert "commit unknown ->" in done.output
    assert "A part with an unknown commit could be running newer code than this." in done.output


def test_an_alias_moved_by_something_else_stops_the_update_with_a_clear_sentence(
    installed: Installed,
) -> None:
    rewind(installed)
    moto = installed.moto
    lam = moto.client("lambda")
    kept = lam.get_function_configuration(FunctionName=LIFECYCLE, Qualifier="live")
    lam.update_function_configuration(
        FunctionName=LIFECYCLE, Environment={"Variables": kept["Environment"]["Variables"]}
    )
    moto.hold("lambda:PublishVersion")
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    moto.wait_held("lambda:PublishVersion")
    lam.update_alias(FunctionName=TOKEN, Name="live", FunctionVersion=installed.old[TOKEN])
    moto.release("lambda:PublishVersion")
    done = terminal.finish()
    assert done.code == 1, done.output[-3000:]
    assert "was changed by something else while I was moving it" in done.output
    assert release_parameter(moto) == installed.base


def test_a_function_killed_between_its_alias_move_and_its_check_is_found_and_the_rest_still_moves(
    installed: Installed,
) -> None:
    rewind(installed)
    moto = installed.moto
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    moto.hold("lambda:Invoke")
    terminal.send("yes")
    moto.wait_held("lambda:Invoke")
    terminal.process.kill()
    killed = terminal.finish()
    moto.release("lambda:Invoke", abandon=True)
    assert live(moto)[TOKEN]["version"] != installed.old[TOKEN], killed.output[-2500:]
    assert live(moto)[TOKEN]["sha"] == installed.new[TOKEN]
    moto.set_answer(TOKEN, json.dumps({"refused": "internal_error"}))
    try:
        done = update(installed)
        assert done.code == 1, done.output[-3000:]
        out = done.output.replace("\r", "")
        settled(installed, dict.fromkeys(ORDER, True))
        assert "The token function runs this commit but fails its check" in out
        assert f"Its logs are in /aws/lambda/{TOKEN}." in out
        assert "aws lambda update-alias" not in out
        assert "--allow-older" in out
        again = update(installed)
        assert again.code == 1, again.output[-3000:]
        assert "Nothing to change" not in again.output
        assert "The token function runs this commit but fails its check" in again.output
    finally:
        moto.set_answer(TOKEN, None)
    fixed = update(installed)
    assert fixed.code == 0, fixed.output[-3000:]
    assert "Nothing to change" in fixed.output


def test_a_check_that_could_not_be_asked_is_not_a_failure_and_after_a_move_it_puts_back(
    installed: Installed,
) -> None:
    moto = installed.moto
    assert update(installed).code in (0, 1)
    moto.deny("lambda:Invoke")
    try:
        done = update(installed)
        out = done.output.replace("\r", "")
        assert done.code == 1, out[-3000:]
        assert "couldn't be checked" in out
        assert "FAILING" not in out
        assert "fails its check" not in out
        assert "Nothing to change" not in out
        rewind(installed)
        moved = update(installed)
        text = moved.output.replace("\r", "")
        assert moved.code == 1, text[-3000:]
        assert "it could not be checked" in text
        assert f"I moved its live alias back to version {installed.old[TOKEN]}." in text
        assert live(moto)[TOKEN]["version"] == installed.old[TOKEN]
    finally:
        moto.allow("lambda:Invoke")
    assert update(installed).code == 0


def test_a_failed_note_in_the_commit_file_on_the_nothing_to_change_path_is_a_warning(
    installed: Installed,
) -> None:
    moto = installed.moto
    assert update(installed).code == 0
    moto.client("s3").delete_object(Bucket=STATE_BUCKET, Key="settings/commits.json")
    moto.deny("s3:PutCommitsFile")
    try:
        done = update(installed)
    finally:
        moto.allow("s3:PutCommitsFile")
    assert done.code == 0, done.output[-3000:]
    assert "Warning: I couldn't write settings/commits.json" in done.output
    assert update(installed).code == 0


def test_an_error_around_the_api_that_is_not_its_check_says_where_it_and_the_release_stand(
    installed: Installed,
) -> None:
    rewind(installed)
    moto = installed.moto
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    installed.health.on_ask = lambda: moto.deny("lambda:GetAlias")
    terminal.send("yes")
    done = terminal.finish()
    installed.health.on_ask = None
    moto.allow("lambda:GetAlias")
    out = done.output.replace("\r", "")
    assert done.code == 1, out[-3000:]
    assert "I couldn't read which version of relay-api its live alias serves" in out
    assert "I couldn't read which version the API's alias serves now." in out
    assert f"The worker's release was left at {installed.head[:12]}." in out
    assert "I couldn't read the install back to check it" in out
    again = update(installed)
    assert again.code == 0, again.output[-3000:]


def test_a_worker_that_wakes_before_the_api_moves_stops_the_update_where_it_is(
    installed: Installed,
) -> None:
    rewind(installed)
    moto = installed.moto
    ec2 = moto.client("ec2")
    moto.hold("ssm:PutParameter")
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    terminal.send("yes")
    moto.wait_held("ssm:PutParameter")
    ec2.start_instances(InstanceIds=[machine_id(moto)])
    moto.release("ssm:PutParameter")
    done = terminal.finish()
    out = done.output.replace("\r", "")
    ec2.stop_instances(InstanceIds=[machine_id(moto)])
    assert done.code == 1, out[-3000:]
    assert "I stopped before moving the API" in out
    assert f"  Notify function     at {installed.head[:12]}" in out
    assert "  API                 BEHIND" in out
    assert f"The worker's release is set to {installed.head[:12]}, and I left it" in out
    assert "once the worker has stopped" in out
    settled(installed, {TOKEN: True, LIFECYCLE: True, NOTIFY: True, API: False})
    assert release_parameter(moto) == installed.head
    again = update(installed)
    assert again.code == 0, again.output[-3000:]
    settled(installed, dict.fromkeys(ORDER, True))


def test_a_rollback_that_fails_prints_the_command_that_does_it_by_hand(
    installed: Installed,
) -> None:
    rewind(installed)
    moto = installed.moto
    installed.health.status = 500
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    installed.health.on_ask = lambda: moto.deny("lambda:UpdateAlias")
    terminal.send("yes")
    done = terminal.finish()
    installed.health.on_ask = None
    installed.health.status = 200
    moto.allow("lambda:UpdateAlias")
    out = done.output.replace("\r", "")
    assert done.code == 1, out[-3000:]
    assert "could not be moved back" in out
    assert f"I couldn't move {LIFECYCLE} back to version {installed.old[LIFECYCLE]}" in out
    assert (
        f"aws lambda update-alias --function-name {LIFECYCLE} --name live --function-version "
        f"{installed.old[LIFECYCLE]}"
    ) in out
    again = update(installed)
    assert again.code == 0, again.output[-3000:]
    settled(installed, dict.fromkeys(ORDER, True))


def test_a_damaged_commit_file_is_replaced_by_update_and_by_up(installed: Installed) -> None:
    rewind(installed)
    moto = installed.moto
    s3 = moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/commits.json", Body=b"{damaged")
    done = update(installed)
    assert done.code == 0, done.output[-3000:]
    assert "settings/commits.json was damaged, so I replaced it with a new one." in done.output
    assert [record(moto, name) for name in ORDER] == [installed.head] * 4
    rewind(installed)
    s3.put_object(Bucket=STATE_BUCKET, Key="settings/commits.json", Body=b"[1, 2")
    again = run_with_yes(installed.sandbox, UP_ARGS)
    assert again.code == 0, again.output[-3000:]
    assert "settings/commits.json was damaged, so I replaced it with a new one." in again.output
    body = s3.get_object(Bucket=STATE_BUCKET, Key="settings/commits.json")["Body"].read()
    known = {e["sha"]: e["commit"] for e in json.loads(body)["entries"]}
    assert known[installed.new[API]] == installed.head
    assert update(installed).code == 0


def test_a_commit_file_that_cannot_be_read_stops_update_before_anything_changes(
    installed: Installed,
) -> None:
    rewind(installed)
    moto = installed.moto
    moto.make_unreadable("settings/commits.json")
    mark = len(moto.writes())
    try:
        done = update(installed)
        written = moto.writes()[mark:]
    finally:
        moto.make_unreadable(None)
    assert done.code == 1, done.output[-3000:]
    assert "I couldn't read settings/commits.json" in done.output
    assert "Type yes" not in done.output
    assert written == [], written


def test_a_machine_that_is_gone_is_said_on_the_screen_and_does_not_stop_the_update(
    installed: Installed,
) -> None:
    rewind(installed)
    moto = installed.moto
    moto.client("ec2").terminate_instances(InstanceIds=[machine_id(moto)])
    done = update(installed)
    out = done.output.replace("\r", "")
    assert "is gone. Neither `update` nor `up` replaces a worker yet, so I move the rest." in out
    assert "started while I ran" not in out
    assert done.code == 0, out[-3000:]
    settled(installed, dict.fromkeys(ORDER, True))

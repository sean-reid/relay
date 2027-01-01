"""What the update tests share: the helpers that read the stand-in, the install made by an
older commit, and the one made by this checkout."""

import dataclasses
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from health_stand_in import Health
from older_commit import clone_at, git
from stand_in_state import Standard, restore, snapshot

import deploy_dashboard
from aws_sandbox import REGION, Sandbox, make_sandbox
from bundle_fixture import REFERENCE
from relay_cloud import bucket, build, lambdas
from relay_cloud.checkout import Checkout, find
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from stand_in_world import (
    ACCOUNT,
    Moto,
    Released,
    Result,
    require_programs,
    run_with_yes,
)

BASE = os.environ.get("RELAY_UPDATE_BASE", "f8c20006a64a88506c8ab542746252be002ce291")
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
ARGS = ["--profile", "stand-in", "--region", REGION]
UP_ARGS = [*ARGS, "--email", "owner@example.com", "--month-limit-usd", "7"]
TOKEN, LIFECYCLE, NOTIFY, API = (
    "relay-github-token",
    "relay-lifecycle",
    "relay-notify",
    "relay-api",
)
ORDER = (TOKEN, LIFECYCLE, NOTIFY, API)
RELEASE = "/relay/host/release"
STALE_PAGE = b"<html>an older dashboard</html>"

OLDER = "older"


@dataclasses.dataclass
class Installed:
    """An install the update tests start from, and what they compare it with."""

    moto: Moto
    sandbox: Sandbox
    server: Health | None
    root: Path
    head: str
    base: str
    old: dict[str, str]
    new: dict[str, str]
    keep: Path | None = None

    @property
    def health(self) -> Health:
        assert self.server is not None
        return self.server

    def restore(self) -> None:
        """Puts the install back as it was made, with the health check answering and nothing
        held, denied or answered otherwise."""
        assert self.keep is not None
        restore(self.moto, self.sandbox.home, OLDER, self.keep)
        if self.server is not None:
            self.server.status, self.server.on_ask = 200, None


FIRST_API = "abba392d46eb863c4588657a5e827b3b53d823ca"
WORKER_AT = "0639bc59afee0e518abecaf5c71acd3136facef4"
REFUSED = "Extra inputs are not permitted"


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


def drift(moto: Moto) -> None:
    """A setting changed behind the install's back, which the plan puts right."""
    lam = moto.client("lambda")
    config = lam.get_function_configuration(FunctionName=LIFECYCLE)
    variables = config["Environment"]["Variables"] | {"RELAY_TOPIC_ARN": "arn:aws:sns:drifted"}
    lam.update_function_configuration(FunctionName=LIFECYCLE, Environment={"Variables": variables})


def current_of(standard: Standard) -> Installed:
    """The install this checkout made, put back, with its worker stopped."""
    standard.restore()
    moto = standard.moto
    moto.client("ec2").stop_instances(InstanceIds=[machine_id(moto)])
    root = find().root
    head = git(root, "rev-parse", "HEAD")
    return Installed(moto, standard.sandbox, None, root, head, head, {}, {})


def advice_applied(i: Installed) -> str:
    config = i.moto.client("lambda").get_function_configuration(FunctionName=API)
    return str(config["Environment"]["Variables"]["RELAY_ROUTING_REPOSITORIES"])


def settings_versions(i: Installed) -> int:
    found = i.moto.client("s3").list_object_versions(
        Bucket=STATE_BUCKET, Prefix="settings/platform.json"
    )
    return len(found["Versions"])


def match_dashboard(moto: Moto, root: Path) -> None:
    """Puts this checkout's dashboard in the older install's bucket, so that the one stale page
    is the only difference whatever the dashboard's sources did since the older commit."""
    s3 = moto.client("s3")
    bucket_name = dashboard_bucket(moto)
    files = deploy_dashboard.read_dist(Checkout(root).dashboard(os.environ, reuse=True))
    config = bytes(s3.get_object(Bucket=bucket_name, Key="config.json")["Body"].read())
    remote = deploy_dashboard.list_remote(s3, bucket_name, [*files, "config.json"])
    actions = deploy_dashboard.plan(files, remote, config)
    changes = [action for action in actions if action.kind != "skip"]
    assert deploy_dashboard.apply(s3, bucket_name, changes) == len(changes)


def make_older(moto: Moto, factory: pytest.TempPathFactory) -> Installed:
    """The install an older commit's own `up` makes, with its drift and its stale dashboard, its
    worker stopped, and saved so that a test puts it back in a moment."""
    require_programs()
    moto.reset()
    iam = moto.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(factory.mktemp("older") / "home", moto.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    health = Health()
    sandbox.env["RELAY_TEST_HEALTH"] = health.url
    root = find().root
    released = clone_at(root, factory.mktemp("base") / "relay", BASE)
    made = run_with_yes(sandbox, UP_ARGS, released=released)
    assert made.code == 0, made.output[-4000:]
    old = versions(moto)
    packages = {
        TOKEN: build.package_broker(Checkout(root), os.environ, reuse=True),
        LIFECYCLE: build.package_api(Checkout(root), os.environ, reuse=True),
    }
    new = {name: lambdas.package_sha(path) for name, path in packages.items()}
    new[NOTIFY] = new[API] = new[LIFECYCLE]
    moto.client("ec2").stop_instances(InstanceIds=[machine_id(moto)])
    match_dashboard(moto, root)
    moto.client("s3").put_object(Bucket=dashboard_bucket(moto), Key="index.html", Body=STALE_PAGE)
    drift(moto)
    keep = factory.mktemp("older-kept") / "home"
    snapshot(moto, sandbox.home, OLDER, keep)
    return Installed(
        moto, sandbox, health, root, git(root, "rev-parse", "HEAD"), BASE, old, new, keep
    )


def first_api_zip(root: Path, factory: pytest.TempPathFactory) -> Path:
    """The API package of a commit from before pull_title existed."""
    clone = factory.mktemp("first") / "relay"
    clone_at(root, clone, FIRST_API)
    subprocess.run(
        [str(clone / "scripts" / "package-api.sh")], check=True, capture_output=True, timeout=900
    )
    return clone / "dist" / "relay-api.zip"


def limit_applied(i: Installed) -> str:
    config = i.moto.client("lambda").get_function_configuration(FunctionName=TOKEN)
    return str(config["Environment"]["Variables"]["RELAY_BROKER_HOURLY_LIMIT"])

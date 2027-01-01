"""An installed release deploys what a checkout of its commit deploys, and `relay cloud up` runs
from it with OpenTofu and uv alone."""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from stand_in_state import build_once
from up_install_world import ARGS, STATE_BUCKET, cloud_dir

import build_dist
from aws_sandbox import Sandbox
from relay_cloud import build, checkout, tofu
from relay_cloud.aws import without_aws
from relay_cloud.installed_source import Installed
from relay_cloud.parts import SCRIPTS
from stand_in_world import Moto, run_with_yes

pytestmark = pytest.mark.tofu

ROOT = Path(__file__).resolve().parents[3]
PROGRAMS = [
    "bash",
    "env",
    "tofu",
    "uv",
    "dirname",
    "rm",
    "mkdir",
    "find",
    "sed",
    "touch",
    "wc",
    "tr",
    "awk",
    "sort",
    "chmod",
]
ACCOUNT = "123456789012"


@pytest.fixture(scope="module")
def unpacked(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """This commit's wheel, unpacked, and recorded as a published release records itself."""
    build_once()
    wheel = build_dist.build(ROOT, tmp_path_factory.mktemp("dist"))
    into = tmp_path_factory.mktemp("installed")
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(into)
    record = into / "relay_cloud" / "_deploy" / "provenance.json"
    found = json.loads(record.read_text())
    record.write_text(json.dumps({**found, "published": True, "dirty": False}))
    return into


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digests(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): digest(p)
        for p in folder.rglob("*")
        if p.is_file() and p.name != ".complete"
    }


def tracked(*paths: str) -> list[str]:
    listing = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--", *paths],
        capture_output=True,
        text=True,
        check=True,
    )
    return listing.stdout.splitlines()


def test_the_wheels_deploy_inputs_are_the_checkouts_file_by_file(
    unpacked: Path, tmp_path: Path
) -> None:
    """A file added to infra or to a bundle that does not reach the wheel fails here."""
    source = Installed(unpacked / "relay_cloud" / "_deploy", tmp_path / "home")
    source.ready()
    held = checkout.find()
    names = [*tracked(*build_dist.INFRA), *build_dist.DEPLOY_FILES]
    names += tracked(":(glob)packages/*/pyproject.toml", ":(glob)packages/*/src/**")
    names += [f"dashboard/dist/{n}" for n in digests(ROOT / "dashboard" / "dist")]
    assert digests(source.root) == {name: digest(ROOT / name) for name in names}
    for name in names:
        assert (source.root / name).stat().st_mode & 0o111 == (ROOT / name).stat().st_mode & 0o111
    for script in SCRIPTS.values():
        text = (ROOT / "scripts" / script).read_text()
        bundled = re.findall(r"for package in ([a-z ]+); do", text)[0].split()
        for member in bundled:
            assert (source.root / "packages" / member / "src").is_dir(), member
    for kind, modules in (("bootstrap", ()), ("platform", ("infra/relay",))):
        for name, made_from in (("wheel", source), ("checkout", held)):
            target = tmp_path / name / kind
            tofu.prepare(made_from, f"infra/{kind}", target, ACCOUNT, None, modules)
    assert digests(tmp_path / "wheel") == digests(tmp_path / "checkout")
    assert source.module_digest({}) == held.module_digest({})
    for name, made_from in (("wheel", source), ("checkout", held)):
        assert {p.as_posix() for p in made_from.files("infra/relay")} == set(
            tracked("infra/relay")
        ), name


def members(package: Path) -> dict[str, tuple[str, int]]:
    """Each file of a Lambda package, but the two that name where it was installed from."""
    with zipfile.ZipFile(package) as archive:
        return {
            name: (
                hashlib.sha256(archive.read(name)).hexdigest(),
                archive.getinfo(name).external_attr >> 16,
            )
            for name in archive.namelist()
            if not name.endswith((".dist-info/RECORD", ".dist-info/direct_url.json"))
        }


def built_from_a_checkout(folder: Path) -> Path:
    """The packages a checkout of this commit builds, made now, apart from the copy that other
    test processes share."""
    paths = ("packages", "scripts", "pyproject.toml", "uv.lock", "version.txt", ".python-version")
    for name in tracked(*paths):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, folder / name)
    held = checkout.Checkout(folder)
    env = without_aws(os.environ)
    build.package_api(held, env)
    build.package_broker(held, env)
    return held.dist


def installed_environment(sandbox: Sandbox, unpacked: Path, programs: Path) -> None:
    programs.mkdir()
    for name in PROGRAMS:
        real = shutil.which(name, path=sandbox.env["PATH"])
        assert real, name
        (programs / name).symlink_to(real)
    sandbox.env["PATH"] = str(programs)
    sandbox.env["PYTHONPATH"] = str(unpacked)
    sandbox.env.pop("RELAY_TEST_REUSE_BUILD")
    if offline := os.environ.get("UV_OFFLINE"):
        sandbox.env["UV_OFFLINE"] = offline


def test_up_and_update_run_from_an_installed_release(
    world: tuple[Moto, Sandbox], unpacked: Path, tmp_path: Path
) -> None:
    moto, sandbox = world
    print(f"stand-in: {moto.endpoint}")
    installed_environment(sandbox, unpacked, tmp_path / "programs")
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 0, done.output[-4000:]
    # "node" in quotes is the name of a sandbox image.
    named = r'(?<![\w"/-])(git|node|npm|clone|checkout)(?![\w"-])|uv run|this folder'
    assert not re.search(named, done.output), done.output
    assert "relay login" in done.output
    (tree,) = (sandbox.home / ".relay" / "cloud" / "source").glob("[!.]*")
    record = json.loads((unpacked / "relay_cloud" / "_deploy" / "provenance.json").read_text())
    assert (cloud_dir(sandbox) / "bootstrap" / "terraform.tfstate").is_file()
    s3 = moto.client("s3")
    settings = json.loads(
        s3.get_object(Bucket=STATE_BUCKET, Key="settings/platform.json")["Body"].read()
    )
    assert settings["worker_release"] == record["commit"]
    noted = json.loads(
        s3.get_object(Bucket=STATE_BUCKET, Key="settings/commits.json")["Body"].read()
    )
    assert {(e["commit"], e["version"]) for e in noted["entries"]} == {
        (record["commit"], record["version"])
    }
    made = built_from_a_checkout(tmp_path / "checkout")
    for name in ("relay-api.zip", "relay-broker.zip"):
        assert members(tree / "dist" / name) == members(made / name), name

    again = run_with_yes(sandbox, ARGS[:4], command="update")
    assert again.code == 0, again.output[-4000:]
    assert "Nothing to change" in again.output

    lam = moto.client("lambda")
    rejected = io.BytesIO()
    with zipfile.ZipFile(rejected, "w") as archive:
        archive.writestr("relay_api/handler.py", "raise SystemExit\n")
    lam.update_function_code(FunctionName="relay-api", ZipFile=rejected.getvalue())
    machines = moto.client("ec2").describe_instances()["Reservations"]
    moto.client("ec2").stop_instances(InstanceIds=[machines[0]["Instances"][0]["InstanceId"]])
    repaired = run_with_yes(sandbox, ARGS[:4], command="update")
    assert repaired.code == 0, repaired.output[-4000:]
    assert "to replace the code its last deploy left behind" in " ".join(repaired.output.split())
    latest = lam.get_function_configuration(FunctionName="relay-api")["CodeSha256"]
    live = lam.get_function_configuration(FunctionName="relay-api", Qualifier="live")
    assert latest == live["CodeSha256"]

    newer = "f" * 40
    moto.client("ssm").put_parameter(
        Name="/relay/host/release", Value=newer, Type="String", Overwrite=True
    )
    for command in ("up", "update"):
        refused = run_with_yes(sandbox, ARGS if command == "up" else ARGS[:4], command=command)
        assert refused.code == 1, refused.output[-4000:]
        said = " ".join(refused.output.split())
        assert f"runs commit {newer[:12]}" in said
        assert "--allow-older" in said

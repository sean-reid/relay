"""The release wheel: what is in it, what it needs, and how it finds its data."""

import configparser
import hashlib
import json
import re
import subprocess
import sys
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path
from typing import Any

import pytest
import yaml

import build_dist
from relay_controller.environments import ENVIRONMENTS
from relay_domain.installed import WHEEL

ROOT = Path(__file__).resolve().parents[2]
RELEASE = (ROOT / "version.txt").read_text().strip()


def tracked(path: str) -> list[str]:
    listing = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--", path], capture_output=True, text=True, check=True
    ).stdout
    return listing.splitlines()


def members() -> list[dict[str, Any]]:
    return [
        tomllib.loads(path.read_text())["project"]
        for path in sorted(ROOT.glob("packages/*/pyproject.toml"))
    ]


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_dist.build(ROOT, tmp_path_factory.mktemp("dist"))


@pytest.fixture(scope="module")
def unpacked(wheel: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    into = tmp_path_factory.mktemp("unpacked")
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(into)
    return into


def info(wheel: Path, name: str) -> str:
    with zipfile.ZipFile(wheel) as archive:
        return archive.read(f"relay_app-{RELEASE}.dist-info/{name}").decode()


def test_the_wheel_is_named_for_the_release(wheel: Path) -> None:
    assert wheel.name == f"relay_app-{RELEASE}-py3-none-any.whl"
    assert build_dist.project(ROOT)["name"] == WHEEL


def test_the_wheel_holds_the_members_and_the_data_and_nothing_else(wheel: Path) -> None:
    wanted = set()
    for name in tracked("packages"):
        parts = Path(name).parts
        if parts[2] == "src":
            wanted.add("/".join(parts[3:]))
    packages = {path.name for path in ROOT.glob("packages/*/src/relay_*")}
    assert packages == {name.split("/")[0] for name in wanted}
    wanted |= {f"relay_controller/_images/{n.removeprefix('images/')}" for n in tracked("images")}
    wanted |= {
        f"relay_cli/_skills/handoff/{n.removeprefix('skills/handoff/')}"
        for n in tracked("skills/handoff")
    }
    with zipfile.ZipFile(wheel) as archive:
        found = {name for name in archive.namelist() if ".dist-info/" not in name}
    assert found == wanted
    private = re.compile(r"(^|/)(tests|infra|__pycache__)/|(^|/)(test_[^/]*|conftest)\.py$|\.env")
    assert [name for name in found if private.search(name)] == []


def test_the_wheel_needs_everything_any_member_needs(wheel: Path) -> None:
    own = {table["name"] for table in members()}
    needed = set()
    for table in members():
        for group in (table["dependencies"], *table.get("optional-dependencies", {}).values()):
            needed |= {need for need in group if re.split(r"[\[<>=!~ ;]", need)[0] not in own}
    metadata = Parser().parsestr(info(wheel, "METADATA"))
    listed = {need.replace(" ", "") for need in metadata.get_all("Requires-Dist", [])}
    assert listed == needed
    assert any(need.startswith("uvicorn") for need in listed)


def test_the_wheel_has_every_command_of_every_member(wheel: Path) -> None:
    wanted = {k: v for table in members() for k, v in table.get("scripts", {}).items()}
    parsed = configparser.ConfigParser()
    parsed.read_string(info(wheel, "entry_points.txt"))
    assert dict(parsed["console_scripts"]) == wanted
    assert "relay" in wanted


def test_two_members_cannot_name_one_command(tmp_path: Path) -> None:
    for name, target in (("relay", "a:main"), ("other", "b:main")):
        folder = tmp_path / "packages" / name
        folder.mkdir(parents=True)
        (folder / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\ndependencies = []\n[project.scripts]\nx = "{target}"\n'
        )
    with pytest.raises(ValueError, match="two members name a command x"):
        build_dist.project(tmp_path)


def from_wheel(unpacked: Path, code: str) -> subprocess.CompletedProcess[str]:
    """Run CODE with the unpacked wheel ahead of the workspace's own packages."""
    return subprocess.run(
        [sys.executable, "-I", "-c", f"import sys\nsys.path.insert(0, {str(unpacked)!r})\n{code}"],
        cwd=unpacked,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_an_image_has_one_tag_from_a_checkout_and_from_a_wheel(unpacked: Path) -> None:
    done = from_wheel(
        unpacked,
        "import json\n"
        "from relay_controller.dockerio import IMAGES\n"
        "from relay_controller.environments import ENVIRONMENTS\n"
        "print(json.dumps([str(IMAGES), {n: s.tag for n, s in ENVIRONMENTS.items()}]))",
    )
    assert done.returncode == 0, done.stderr
    images, tags = json.loads(done.stdout)
    assert Path(images) == unpacked / "relay_controller" / "_images"
    assert tags == {name: spec.tag for name, spec in ENVIRONMENTS.items()}


def test_hints_from_a_wheel_name_the_command_alone(unpacked: Path) -> None:
    done = from_wheel(
        unpacked,
        "from relay_domain.commandline import from_checkout\n"
        "from relay_publish.brokered import COMMAND\n"
        "print(from_checkout('publish'), COMMAND, sep='|')",
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "relay publish|uv run relay cloud up"


def test_the_skill_comes_from_the_wheel(unpacked: Path) -> None:
    done = from_wheel(unpacked, "from relay_cli.skill import skill_dir\nprint(skill_dir())")
    assert done.returncode == 0, done.stderr
    found = Path(done.stdout.strip())
    assert found == unpacked / "relay_cli" / "_skills" / "handoff"
    assert digests(found) == digests(ROOT / "skills" / "handoff")


def digests(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob("*.md")}


@pytest.mark.parametrize("command", ["up", "status", "update", "limit", "down", "finish", "module"])
def test_cloud_commands_from_a_wheel_ask_for_a_checkout(unpacked: Path, command: str) -> None:
    done = from_wheel(unpacked, f"from relay_app.main import app\napp(['cloud', {command!r}])")
    assert done.returncode == 1, done.stderr
    assert "need a relay checkout for now" in done.stderr
    assert "Traceback" not in done.stderr
    assert done.stdout == ""


def test_the_readme_installs_the_released_version() -> None:
    readme = (ROOT / "README.md").read_text()
    block = re.search(
        r"<!-- x-release-please-start-version -->\n(.*?)<!-- x-release-please-end -->",
        readme,
        re.S,
    )
    assert block is not None
    # release-please rewrites the first version on a line, and reads "1.2.3-py3" as one.
    assert re.findall(r"\d+\.\d+\.\d+\S*", block.group(1)) == [RELEASE]
    assert "releases/download/v$v/relay_app-$v-py3-none-any.whl" in block.group(1)
    config = json.loads((ROOT / "release-please-config.json").read_text())
    assert "README.md" in config["packages"]["."]["extra-files"]


def test_a_release_gets_the_wheel_from_the_same_workflow() -> None:
    workflow = (ROOT / ".github" / "workflows" / "release-please.yml").read_text()
    jobs = yaml.safe_load(workflow)["jobs"]
    assert jobs["wheel"]["needs"] == "release-please"
    assert jobs["wheel"]["if"] == "needs.release-please.outputs.release_created == 'true'"
    runs = [step["run"] for step in jobs["wheel"]["steps"] if "run" in step]
    assert [run.split()[0] for run in runs] == [
        "python3",
        "scripts/smoke_install.sh",
        "gh",
    ]

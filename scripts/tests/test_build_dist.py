"""The release wheel: what is in it, what it needs, and how it finds its data."""

import configparser
import hashlib
import json
import os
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


def git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True
    ).stdout


def members() -> list[dict[str, Any]]:
    return [
        tomllib.loads(path.read_text())["project"]
        for path in sorted(ROOT.glob("packages/*/pyproject.toml"))
    ]


def a_dashboard(folder: Path) -> Path:
    for name in ("index.html", "sw.js", "manifest.webmanifest", "assets/app.js"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(f"{name}\n")
    return folder


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    dashboard = a_dashboard(tmp_path_factory.mktemp("dashboard"))
    return build_dist.build(ROOT, tmp_path_factory.mktemp("dist"), dashboard)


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
    tree = [
        *tracked("infra/bootstrap"),
        *tracked("infra/platform"),
        *tracked("infra/relay"),
        *build_dist.DEPLOY_FILES,
        *(n for n in tracked("packages") if n.endswith("/pyproject.toml") and n.count("/") == 2),
        *(
            f"dashboard/dist/{n}"
            for n in ("index.html", "sw.js", "manifest.webmanifest", "assets/app.js")
        ),
    ]
    wanted |= {f"relay_cloud/_deploy/tree/{name}" for name in tree}
    wanted.add("relay_cloud/_deploy/provenance.json")
    with zipfile.ZipFile(wheel) as archive:
        found = {name for name in archive.namelist() if ".dist-info/" not in name}
    assert found == wanted
    private = re.compile(
        r"(^|/)(tests|examples|\.terraform|__pycache__)/|(^|/)(test_[^/]*|conftest)\.py$"
        r"|\.env|tfstate"
    )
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
    assert done.stdout.strip() == "relay publish|relay cloud up"


def test_the_skill_comes_from_the_wheel(unpacked: Path) -> None:
    done = from_wheel(unpacked, "from relay_cli.skill import skill_dir\nprint(skill_dir())")
    assert done.returncode == 0, done.stderr
    found = Path(done.stdout.strip())
    assert found == unpacked / "relay_cli" / "_skills" / "handoff"
    assert digests(found) == digests(ROOT / "skills" / "handoff")


def digests(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob("*.md")}


def test_the_wheel_records_what_it_was_built_from(unpacked: Path) -> None:
    record = json.loads((unpacked / "relay_cloud" / "_deploy" / "provenance.json").read_text())
    head = git("rev-parse", "HEAD").strip()
    assert record["commit"] == head
    assert record["version"] in (RELEASE, f"{RELEASE}+g{head[:12]}")
    assert record["history"] == git("rev-list", "HEAD").split()
    for name, entry in record["files"].items():
        held = (unpacked / entry["at"]).read_bytes()
        assert hashlib.sha256(held).hexdigest() == entry["sha256"], name


@pytest.mark.parametrize(
    "arguments",
    [["up"], ["update"], ["module"], ["finish", "--outputs", "outputs.json"]],
    ids=lambda arguments: arguments[0],
)
def test_a_cloud_command_from_a_wheel_reads_its_inputs_from_the_wheel(
    unpacked: Path, tmp_path: Path, arguments: list[str]
) -> None:
    programs = tmp_path / "programs"
    programs.mkdir()
    (programs / "tofu").write_text('#!/bin/sh\necho \'{"terraform_version": "1.12.4"}\'\n')
    (programs / "uv").write_text("#!/bin/sh\nexit 1\n")
    for program in programs.iterdir():
        program.chmod(0o755)
    record = json.loads((unpacked / "relay_cloud" / "_deploy" / "provenance.json").read_text())
    (tmp_path / "outputs.json").write_text("{}")
    flags = ["--profile", "no-such-profile", "--region", "us-west-2", *arguments[1:]]
    env = {
        "PATH": str(programs),
        "HOME": str(tmp_path),
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": str(tmp_path / "none"),
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "none"),
    }
    code = f"from relay_app.main import app\napp({['cloud', arguments[0], *flags]!r})"
    done = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys\nsys.path.insert(0, {str(unpacked)!r})\n{code}"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert done.returncode == 1, done.stderr
    stopped = "differ from its commit" if record["dirty"] else "ProfileNotFound"
    assert stopped in done.stderr or "ProfileNotFound" in done.stderr
    (tree,) = (tmp_path / ".relay" / "cloud" / "source").glob("[!.]*")
    assert (tree / "infra" / "platform" / "versions.tf").is_file()
    assert (tree / "dashboard" / "dist" / "index.html").is_file()
    said = done.stdout + done.stderr
    assert not re.search(r"\b(git|node|npm|clone|checkout)\b", said), said


def referenced() -> set[str]:
    """Every file a deploy from a checkout reads, found from what names it."""
    found: set[str] = set()
    sources = ROOT / "packages" / "cloud" / "src" / "relay_cloud"
    for module in sources.glob("*.py"):
        text = module.read_text()
        found |= {f"scripts/{n}" for n in re.findall(r'scripts / "([\w.]+)"', text)}
        found |= {f"scripts/{n}.py" for n in re.findall(r'import_module\("(deploy_\w+)"\)', text)}
        for folder in re.findall(r'"(infra/\w+)"|infra\("(\w+)"\)', text):
            found.update(tracked(folder[0] or f"infra/{folder[1]}"))
    found |= {f"scripts/{path.name}" for path in (ROOT / "scripts").glob("package-*.sh")}
    members: set[str] = set()
    for name in [n for n in found if n.startswith("scripts/")]:
        text = (ROOT / name).read_text()
        found |= {
            f"scripts/{n}.py" for n in re.findall(r"^(?:from|import) (deploy_\w+)", text, re.M)
        }
        for loop in re.findall(r"for package in ([a-z ]+); do", text):
            members |= set(loop.split())
        if '--project "$root"' in text:
            found |= {"pyproject.toml", "uv.lock"}
    for folder in {n.rsplit("/", 1)[0] for n in found if n.startswith("infra/")}:
        for module in (ROOT / folder).glob("*.tf"):
            text = module.read_text()
            for called in re.findall(r'source\s*=\s*"(\.\.?/[^"]*)"', text):
                found.update(tracked(os.path.normpath(f"{folder}/{called}")))
            read = re.findall(r'"\$\{path\.module\}/([^"$]+)"', text)
            found |= {os.path.normpath(f"{folder}/{n}") for n in read}
    assert members
    for member in members:
        found.update(tracked(f"packages/{member}/src"))
    for project in ROOT.glob("packages/*/pyproject.toml"):
        folder = project.parent.relative_to(ROOT).as_posix()
        found.add(f"{folder}/pyproject.toml")
        named = re.findall(r'(?:path|readme|file)\s*=\s*"([^"]+)"', project.read_text())
        found |= {os.path.normpath(f"{folder}/{n}") for n in named}
    return found


def test_every_file_a_deploy_reads_from_a_checkout_is_in_the_wheel(tmp_path: Path) -> None:
    held = build_dist.deploy_files(ROOT, a_dashboard(tmp_path))
    wanted = referenced()
    assert {"infra/relay/first-boot.sh", "scripts/deploy_api.py", "version.txt"} <= wanted
    assert sorted(wanted - held.keys()) == []


def test_a_wheel_is_not_built_without_the_dashboard(tmp_path: Path) -> None:
    with pytest.raises(
        ValueError, match=r"lacks index\.html, sw\.js, manifest\.webmanifest.*npm ci"
    ):
        build_dist.build(ROOT, tmp_path / "out", tmp_path / "nothing")


def test_a_dashboard_older_than_its_sources_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "dashboard" / "src").mkdir(parents=True)
    source = root / "dashboard" / "src" / "app.ts"
    source.write_text("new\n")
    subprocess.run(["git", "-C", str(root), "init", "--quiet"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    built = a_dashboard(root / "dashboard" / "dist")
    assert build_dist.dashboard_build(root, built)
    later = (built / "index.html").stat().st_mtime + 60
    os.utime(source, (later, later))
    with pytest.raises(ValueError, match="older than the dashboard's sources"):
        build_dist.dashboard_build(root, built)


def test_a_shallow_clone_builds_no_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def shallow(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, "true\n", "")

    monkeypatch.setattr(build_dist, "_git", shallow)
    assert build_dist.main(["--out", str(tmp_path)]) == 1
    assert "git fetch --unshallow" in capsys.readouterr().err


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
    steps = jobs["wheel"]["steps"]
    assert steps[0]["with"]["fetch-depth"] == 0
    runs = [step["run"] for step in steps if "run" in step]
    assert [run.split()[0] for run in runs] == [
        "npm",
        "python3",
        "scripts/smoke_install.sh",
        "gh",
    ]

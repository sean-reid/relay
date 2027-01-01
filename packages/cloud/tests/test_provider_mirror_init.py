"""An init from the mirror a run made links the providers and changes no committed lock file."""

import os
import shutil
import subprocess
from pathlib import Path

import ci_provider_mirror
import pytest

from aws_sandbox import MIRROR
from relay_cloud.checkout import find
from stand_in_world import require_programs

pytestmark = pytest.mark.tofu


def test_an_init_from_the_mirror_links_the_providers_and_leaves_the_committed_lock_as_it_is(
    tmp_path: Path,
) -> None:
    require_programs()
    root = find().root
    named = os.environ.get(MIRROR)
    mirror = Path(named) if named else ci_provider_mirror.build(tmp_path / "mirror")
    work = tmp_path / "work"
    shutil.copytree(
        root / "infra" / "platform", work / "platform", ignore=shutil.ignore_patterns(".terraform")
    )
    shutil.copytree(root / "infra" / "relay", work / "relay")
    home = tmp_path / "tofu-home"
    home.mkdir()
    (home / ".tofurc").write_text(ci_provider_mirror.config(mirror))
    lock = work / "platform" / ".terraform.lock.hcl"
    before = lock.read_text()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TF_IN_AUTOMATION": "1"}
    done = subprocess.run(
        ["tofu", "init", "-backend=false", "-input=false", "-no-color"],
        cwd=work / "platform",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert lock.read_text() == before
    providers = work / "platform" / ".terraform" / "providers"
    installed = [p for p in providers.glob("*/hashicorp/aws/*/*") if p.suffix != ".lock"]
    assert installed
    assert all(path.is_symlink() for path in installed)
    assert all(path.resolve().is_relative_to(mirror.resolve()) for path in installed)

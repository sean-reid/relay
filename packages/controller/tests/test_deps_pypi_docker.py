"""The install against the real PyPI. Set RELAY_REAL_PYPI=1 to run it; CI does not."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from deps_box import ENV
from deps_support import MapSource
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies
from relay_controller.environments import Sandboxes

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(os.environ.get("RELAY_REAL_PYPI") != "1", reason="set RELAY_REAL_PYPI=1"),
]

PYPROJECT = (
    '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
    'dependencies = ["six==1.17.0", "python-dateutil==2.9.0.post0"]\n'
    '[dependency-groups]\ndev = ["pytest==9.2.0"]\n'
)


def test_a_real_uv_lock_installs_from_pypi(docker_image: str, tmp_path: Path) -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv is not on this machine")
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(PYPROJECT)
    subprocess.run(["uv", "lock"], cwd=project, check=True, capture_output=True)
    files = {name: (project / name).read_bytes() for name in ("uv.lock", "pyproject.toml")}
    deps = Dependencies(tmp_path / "cache")
    sandboxes = Sandboxes(DockerSandbox(docker_image))
    try:
        with deps.prepare(sandboxes, MapSource(files), [ENV]) as found:
            sandbox = sandboxes.get(ENV).with_dependencies(found[ENV])
            out, tree, log = tmp_path / "out", tmp_path / "tree", tmp_path / "log"
            out.mkdir()
            tree.mkdir()
            sandbox.run(
                [
                    "sh",
                    "-c",
                    "python -c 'import dateutil, six; print(six.__version__)'; pytest --version",
                ],
                tree,
                env={},
                files={},
                out=out,
                gateway_port=None,
                timeout_seconds=60,
                log=log,
            )
            assert "1.17.0" in log.read_text()
            assert "pytest 9.2.0" in log.read_text()
            assert found[ENV].count >= 5
    finally:
        remove_leftovers()
    assert leftovers() == []

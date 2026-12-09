"""A build killed in the middle of its fetch leaves nothing in the cache that counts."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from deps_box import ENV, box, indexed, project
from deps_support import wheel
from sandbox_fixtures import leftovers, remove_leftovers, session_env

pytestmark = pytest.mark.docker

BUILDER = """
import json, sys
from pathlib import Path
from deps_support import Index, MapSource
from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies
from relay_controller.environments import Sandboxes

spec = json.loads(sys.argv[1])
files = {n: Path(p).read_bytes() for n, p in spec["files"].items()}
served = Index(spec["port"], Path(spec["cert"]), [], {})
deps = Dependencies(Path(spec["cache"]), egress={"python": served.egress()})
with deps.prepare(Sandboxes(DockerSandbox(spec["image"])), MapSource(files), ["shell@project"]):
    print("done", flush=True)
"""


def test_a_build_killed_during_its_fetch_leaves_no_entry_and_the_next_build_works(
    docker_image: str, tmp_path: Path
) -> None:
    built = wheel("relaytest_pkg")
    files = project(**{"relaytest-pkg": built})
    paths = {}
    for name, data in files.items():
        paths[name] = str(tmp_path / f"in-{name}")
        Path(paths[name]).write_bytes(data)
    with box(docker_image, tmp_path, indexed(built), delay=60) as ready:
        spec = {
            "files": paths,
            "port": ready.index.port,
            "cert": str(ready.index.cert),
            "cache": str(tmp_path / "cache"),
            "image": docker_image,
        }
        environment = {**os.environ, **session_env()}
        environment["PYTHONPATH"] = os.pathsep.join(
            [str(Path(__file__).parent / "support"), environment["PYTHONPATH"]]
        )
        child = subprocess.Popen(
            [sys.executable, "-c", BUILDER, json.dumps(spec)],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 120
            while not any(p.startswith("/packages/") for p in ready.index.served):
                assert child.poll() is None, child.stderr.read() if child.stderr else ""
                assert time.monotonic() < deadline, ready.index.served
                time.sleep(0.2)
            child.send_signal(signal.SIGKILL)
        finally:
            child.kill()
            child.wait()
        remove_leftovers()
        assert leftovers() == []
        assert not list((tmp_path / "cache" / "entries").iterdir())
        assert list((tmp_path / "cache" / "tmp").iterdir())

        ready.index.knobs["delay"] = 0
        with ready.prepare(files) as found:
            log = ready.run(found[ENV], "python -c 'import relaytest_pkg; print(1)'")
        assert "\n1\n" in log
        assert len(list((tmp_path / "cache" / "entries").iterdir())) == 1
        assert not list((tmp_path / "cache" / "tmp").iterdir())
    assert leftovers() == []

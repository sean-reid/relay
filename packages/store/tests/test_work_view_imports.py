"""The store-only viewer loads without the controller, the publisher, the worker, or a container client."""

import subprocess
import sys

BANNED = ("relay_controller", "relay_publish", "relay_worker", "relay_gateway", "docker", "boto3")


def test_the_viewer_loads_without_anything_above_the_store() -> None:
    code = (
        "import sys\n"
        "import relay_store.work_view\n"
        f"banned = {BANNED!r}\n"
        "found = sorted(m for m in sys.modules if m.split('.')[0] in banned)\n"
        "assert not found, found\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr

"""The handler loads with the domain and boto3 only, so the API's zip is enough for it."""

import subprocess
import sys

BANNED = (
    "relay_controller",
    "relay_publish",
    "relay_worker",
    "relay_gateway",
    "relay_store",
    "httpx2",
    "docker",
)


def test_the_handler_loads_without_the_controller_the_store_or_an_http_client() -> None:
    code = (
        "import sys\n"
        "import relay_notify.handler\n"
        f"banned = {BANNED!r}\n"
        "found = sorted(m for m in sys.modules if m.split('.')[0] in banned)\n"
        "assert not found, found\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr

"""Put on a child's PYTHONPATH by the tests: label what its sandboxes create with the session,
and write its thread stacks to the file RELAY_TEST_STACKS names on SIGUSR1. The child exits when
the labelling did not apply."""

import faulthandler
import os
import signal
import sys
from collections.abc import Mapping

if stacks := os.environ.get("RELAY_TEST_STACKS"):
    faulthandler.register(signal.SIGUSR1, file=open(stacks, "w"), all_threads=True)  # noqa: SIM115

if label := os.environ.get("RELAY_TEST_LABEL"):
    try:
        from relay_controller import container, sandbox_labels, sandbox_net

        key, _, value = label.partition("=")

        def labelled(labels: Mapping[str, str] | None = None) -> list[str]:
            return sandbox_labels.label_options({**(labels or {}), key: value})

        for module in (container, sandbox_net):
            vars(module)["label_options"] = labelled
            assert f"{key}={value}" in module.label_options(None), module.__name__
    except Exception as error:
        sys.stderr.write(f"session_shim: the session label did not apply: {error!r}\n")
        os._exit(3)

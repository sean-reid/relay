"""Put on a child's PYTHONPATH by the tests: label what its sandboxes create with the session."""

import os
from collections.abc import Mapping

if label := os.environ.get("RELAY_TEST_LABEL"):
    from relay_controller import container, sandbox_labels, sandbox_net

    key, _, value = label.partition("=")

    def labelled(labels: Mapping[str, str] | None = None) -> list[str]:
        return sandbox_labels.label_options({**(labels or {}), key: value})

    for module in (container, sandbox_net):
        vars(module)["label_options"] = labelled

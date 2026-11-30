"""The labels every container and network the sandbox creates carries."""

import hashlib
import socket
import uuid
from collections.abc import Mapping
from pathlib import Path

__all__ = ["INSTANCE", "SANDBOX", "STORE", "label_options", "sandbox_labels", "store_label"]

SANDBOX = "relay.sandbox"
STORE = "relay.store"
INSTANCE = "relay.instance"
THIS_PROCESS = uuid.uuid4().hex


def store_label(root: Path) -> str:
    """Sixteen hex digits naming this machine's store at `root`."""
    text = f"{socket.gethostname()}\0{root.resolve()}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def sandbox_labels(root: Path) -> dict[str, str]:
    """The store label for the scratch root and the instance label of this process."""
    return {STORE: store_label(root), INSTANCE: THIS_PROCESS}


def label_options(labels: Mapping[str, str] | None) -> list[str]:
    """The `--label` arguments for a sandbox object: `relay.sandbox=1` and any `labels`."""
    merged = {**(labels or {}), SANDBOX: "1"}
    return [item for key, value in merged.items() for item in ("--label", f"{key}={value}")]

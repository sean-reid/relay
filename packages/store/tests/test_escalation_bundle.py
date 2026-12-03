"""The store checks the escalation block when it finalizes an upload, as it checks the rest of the manifest."""

import pytest
import yaml

from bundle_fixture import Bundle
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_yaml
from relay_store.errors import UploadError
from relay_store.local import LocalStore


def escalating(bundle: Bundle, to: str) -> None:
    run = load_yaml(bundle.files["run.yaml"].decode())
    run["execution"]["escalation"] = {"to": to, "task_budget_usd": "4.00"}
    run["budget"]["escalation_model_usd"] = "8.00"
    bundle.files["run.yaml"] = yaml.safe_dump(run, sort_keys=False).encode()


def test_an_upload_with_an_escalation_block_is_kept_and_reads_back(
    store: LocalStore, bundle: Bundle
) -> None:
    escalating(bundle, "top-code@1")
    index = store.finalize(bundle.upload(store))
    manifest = store.manifest(index.content_sha256)
    assert manifest_hash(manifest) == index.manifest_sha256
    assert manifest.execution.escalation is not None
    assert manifest.execution.escalation.to == "top-code@1"
    assert str(manifest.budget.escalation_model_usd) == "8.00"


@pytest.mark.parametrize(
    ("to", "problem"),
    [
        ("giant-code@1", "execution.escalation names the route policy giant-code@1"),
        ("grounded-writing@1", "task documentation already runs on grounded-writing@1"),
    ],
)
def test_an_upload_whose_block_names_a_bad_target_is_refused(
    store: LocalStore, bundle: Bundle, to: str, problem: str
) -> None:
    escalating(bundle, to)
    with pytest.raises(UploadError) as refused:
        store.finalize(bundle.upload(store))
    assert any(item.startswith(problem) for item in refused.value.problems)
    assert not (store.root / "inputs").exists()

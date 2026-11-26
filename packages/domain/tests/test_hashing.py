from typing import Any

from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest


def test_hash_ignores_key_order_and_spelled_out_defaults(run_data: dict[str, Any]) -> None:
    reference = manifest_hash(RunManifest.model_validate(run_data))

    reordered = dict(reversed(list(run_data.items())))
    assert manifest_hash(RunManifest.model_validate(reordered)) == reference

    del run_data["policy"]["sandbox_deployment_profile"]
    assert manifest_hash(RunManifest.model_validate(run_data)) == reference


def test_hash_changes_with_meaning(run_data: dict[str, Any]) -> None:
    reference = manifest_hash(RunManifest.model_validate(run_data))
    run_data["tasks"][0]["goal"] += " Also add a CLI."
    assert manifest_hash(RunManifest.model_validate(run_data)) != reference

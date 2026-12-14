"""Requests and bundles for the pass-chance route and the estimate a run view carries."""

import hashlib
import json
from typing import Any

import httpx2
from idp_fixture import FakeIdp

from api_server import call
from bundle_fixture import Bundle
from relay_api.advice import Advisor
from relay_api.pass_chance import PassChance
from relay_domain.estimate import ESTIMATE_FILE
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest


def body(bundle: Bundle, **changes: Any) -> dict[str, Any]:
    manifest = RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))
    return {
        "manifest": manifest.model_dump(mode="json"),
        "brief": bundle.files["brief.md"].decode(),
    } | changes


def ask(api: str, idp: FakeIdp, bundle: Bundle, **changes: Any) -> httpx2.Response:
    return call(api, idp, "POST", "/advice/estimate", json=body(bundle, **changes))


def on(advising: Advisor, **options: Any) -> PassChance:
    options.setdefault("log", lambda line: None)
    return PassChance(advising, **options)


def brief_of(number: int) -> str:
    return f"# Goal\n\nVariation {number} of the brief.\n"


def estimated(bundle: Bundle, chance: float | None = 0.8, **changes: Any) -> Bundle:
    """The bundle with an estimate file for its own manifest, as agentctl estimate writes it."""
    manifest = RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))
    tasks = [
        {
            "id": task.id,
            "kind": task.kind.value,
            "tier": "standard-code",
            "budget_usd": str(task.model_budget_usd),
            "history": 6,
            "low_usd": "0.10",
            "high_usd": "0.40",
            "pass_chance": chance,
        }
        for task in manifest.tasks
    ]
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "commit": manifest.source.commit,
        "acceptance_sha256": hashlib.sha256(bundle.files["acceptance.json"]).hexdigest(),
        "manifest_sha256": manifest_hash(manifest),
        "min_history": 5,
        "runs_read": 12,
        "as_of": "2026-12-12",
        "tasks": tasks,
        "advice": {
            "model": "jev-1.14.0",
            "wording_version": "1",
            "asked_at": "2026-12-12T10:00:00Z",
        },
    }
    bundle.files[ESTIMATE_FILE] = json.dumps(record | changes).encode()
    return bundle


def queue_run(api: str, idp: FakeIdp, sha: str, key: str = "k") -> str:
    made = call(
        api,
        idp,
        "POST",
        "/runs",
        json={"content_sha256": sha},
        headers={"Idempotency-Key": key},
    )
    assert made.status_code == 201, made.text
    return str(made.json()["run"]["run_id"])

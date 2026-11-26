"""Canonical hashes for submitted manifests."""

import hashlib
import json

from pydantic import BaseModel


def canonical_json(model: BaseModel) -> bytes:
    """Serialize with sorted keys and no insignificant whitespace, every default written out."""
    data = model.model_dump(mode="json")
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def manifest_hash(model: BaseModel) -> str:
    return hashlib.sha256(canonical_json(model)).hexdigest()

"""Canonical hashes for submitted manifests."""

import hashlib
import json

from pydantic import BaseModel


def canonical_json(model: BaseModel) -> bytes:
    """Serialize with sorted keys and no insignificant whitespace.

    Fields are written as the model dumps them. A model that drops an unset optional field
    (an empty `milestones`, an unset `pull_title`) leaves it out here too.
    """
    data = model.model_dump(mode="json")
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def manifest_hash(model: BaseModel) -> str:
    return hashlib.sha256(canonical_json(model)).hexdigest()

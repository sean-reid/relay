"""The acceptance manifest as a release from before the `theorem` field of a challenge reads it:
its models forbid unknown fields, so a file that carries one is refused."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition

FORBID = ConfigDict(extra="forbid", frozen=True)


def _without(model: type[BaseModel], name: str) -> dict[str, Any]:
    return {
        key: (field.annotation, field) for key, field in model.model_fields.items() if key != name
    }


OldCheck = create_model(
    "CheckDefinition", __config__=FORBID, **_without(CheckDefinition, "theorem")
)
OldAcceptanceManifest = create_model(
    "AcceptanceManifest",
    __config__=FORBID,
    **{
        **_without(AcceptanceManifest, "checks"),
        "checks": (tuple[OldCheck, ...], Field(min_length=1)),
    },
)

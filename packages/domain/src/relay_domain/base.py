from pydantic import BaseModel, ConfigDict


class Contract(BaseModel):
    """Base for every published contract: unknown keys are errors and values do not change."""

    model_config = ConfigDict(extra="forbid", frozen=True)

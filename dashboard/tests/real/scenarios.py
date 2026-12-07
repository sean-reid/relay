"""The runs each named scenario builds, through the real prepare, submit and carry paths."""

from typing import Any

import escalation
import question_controls
import sample
from seed import Seeder


def build(seeder: Seeder, name: str) -> dict[str, Any]:
    ids: dict[str, Any] = {}
    if name in (
        "default",
        "paged",
        "spend",
        "decisions",
        "unusable",
        "publish",
        "control",
        "escalation",
    ):
        ids = seeder.default()
    if name == "escalation":
        ids |= escalation.seed(seeder)
    if name == "control":
        ids |= seeder.controlled()
    if name == "paged":
        ids["archive"] = seeder.finished(60)
    if name in ("spend", "decisions", "unusable"):
        ids |= seeder.spend()
    if name == "decisions":
        ids["bulk"] = seeder.bulk(25)
    if name == "unusable":
        seeder.damaged()
    ids |= question_controls.seed(seeder, name)
    if name == "sample":
        ids = sample.seed(seeder)
    if name == "wide":
        ids = {"wide": seeder.wide()}
    if name == "long":
        ids = {"long": seeder.long(30)}
    if name == "long-large":
        ids = {"long": seeder.long(450)}
    return ids

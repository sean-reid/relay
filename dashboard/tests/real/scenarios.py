"""The runs each named scenario builds, through the real prepare, submit and carry paths."""

from typing import Any

import advice
import breaking
import carrying
import checked
import escalation
import hinted
import live_status
import question_controls
import sample
from seed import Seeder


def build(seeder: Seeder, name: str) -> dict[str, Any]:
    ids: dict[str, Any] = {}
    if name in (
        "default",
        "paged",
        "spend",
        "unusable",
        "publish",
        "control",
        "escalation",
        "carrying",
        "breaker",
        "damaged-run",
        "damaged-manifest",
        "advice",
    ):
        ids = seeder.default()
    if name == "damaged-run":
        seeder.damage_record(ids["failed"])
    if name == "damaged-manifest":
        ids["manifest"] = seeder.damaged_manifest()
    if name == "advice":
        ids |= advice.seed(seeder)
    if name == "escalation":
        ids |= escalation.seed(seeder)
    if name == "carrying":
        ids |= carrying.seed(seeder)
    if name == "breaker":
        ids |= breaking.seed(seeder)
    if name == "control":
        ids |= seeder.controlled()
    if name == "paged":
        ids["archive"] = seeder.finished(60)
    if name in ("spend", "unusable"):
        ids |= seeder.spend()
    if name == "unusable":
        seeder.damaged()
    ids |= question_controls.seed(seeder, name)
    ids |= hinted.seed(seeder, name)
    ids |= live_status.seed(seeder, name)
    ids |= checked.seed(seeder, name)
    if name == "sample":
        ids = sample.seed(seeder)
    if name == "wide":
        ids = {"wide": seeder.wide()}
    if name == "gave-up":
        ids = {"gaveUp": seeder.gave_up()}
    if name == "long":
        ids = {"long": seeder.long(30)}
    if name == "long-large":
        ids = {"long": seeder.long(450)}
    return ids

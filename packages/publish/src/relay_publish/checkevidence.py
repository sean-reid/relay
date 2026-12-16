"""What the handoff's records say about how much each requirement's checks prove.

The scoping record says which checks failed at the source commit and how each fared against
trivial wrong implementations. The vetting record traces each requirement to its checks and
keeps the mutations of a reference solution that no check rejected. A record that is missing or
describes another handoff is left out, never filled in.
"""

import hashlib
from collections.abc import Mapping

from relay_domain.conventional import prose
from relay_domain.loading import load_json
from relay_domain.manifest import RunManifest
from relay_domain.proof import (
    SCOPING_FILE,
    SCOPING_MAX_BYTES,
    ScopedCheck,
    ScopingRecord,
    scoping_problems,
)
from relay_domain.vetting import (
    VETTING_FILE,
    VETTING_MAX_BYTES,
    VettedCheck,
    VettingRecord,
    vetting_problems,
)
from relay_publish import flagging
from relay_store.errors import StoreError
from relay_store.inputs import Inputs

MAX_REQUIREMENT = 80
HEAD = "What the checks prove, by requirement:"
NO_VETTING = (
    "The vetting record describes another handoff than this run's, so the requirements are not "
    "traced to checks here."
)
NOT_PROVEN = "None of these checks was proven to fail at the source commit."
READING = {
    "fails": "fails at the source commit",
    "passes": "passes at the source commit",
    "wrong_reason": "fails at the source commit for the wrong reason",
    "not_executed": "was not executed when proved",
}


class Records:
    """The scoping and vetting records of a run's inputs. A field is None when the record is
    absent or describes another handoff; `stale_vetting` is true when one was there and did."""

    def __init__(
        self, scoping: ScopingRecord | None, vetting: VettingRecord | None, stale_vetting: bool
    ) -> None:
        self.scoping = scoping
        self.vetting = vetting
        self.stale_vetting = stale_vetting


def _file(inputs: Inputs, revision: str, path: str, limit: int) -> bytes | None:
    if all(entry.path != path for entry in inputs.index(revision).files):
        return None
    data = inputs.input_file(revision, path).read_bytes()
    return data if len(data) <= limit else b""


def read(inputs: Inputs, revision: str, manifest: RunManifest) -> Records:
    """The records the run's inputs hold for this handoff."""
    try:
        acceptance = inputs.input_file(revision, manifest.acceptance.checks_manifest).read_bytes()
        digest = hashlib.sha256(acceptance).hexdigest()
        scoping = _file(inputs, revision, SCOPING_FILE, SCOPING_MAX_BYTES)
        vetting = _file(inputs, revision, VETTING_FILE, VETTING_MAX_BYTES)
    except (StoreError, OSError):
        return Records(None, None, False)
    found_scoping = found_vetting = None
    try:
        if scoping and not scoping_problems(scoping, manifest, digest):
            found_scoping = ScopingRecord.model_validate(load_json(scoping.decode("utf-8")))
        if vetting and not vetting_problems(vetting, manifest, digest):
            found_vetting = VettingRecord.model_validate(load_json(vetting.decode("utf-8")))
    except ValueError:
        pass
    return Records(found_scoping, found_vetting, vetting is not None and found_vetting is None)


def _scored(scoping: ScopingRecord | None) -> dict[tuple[str, str], ScopedCheck]:
    if scoping is None:
        return {}
    return {(task.id, check.id): check for task in scoping.tasks for check in task.checks}


def _clause(task: str, check: VettedCheck, scored: Mapping[tuple[str, str], ScopedCheck]) -> str:
    found = scored.get((task, check.id))
    notes = ["held out"] if check.held_out else []
    if found is not None:
        notes.append(READING[found.classification])
        if found.rejects is not None:
            notes.append(found.rejects.summary)
    return f"{check.id} ({', '.join(notes)})" if notes else check.id


def _survivors(vetting: VettingRecord) -> list[str]:
    lines = []
    for item in vetting.mutated:
        count = len(item.survivors)
        if count:
            noun = "mutation" if count == 1 else "mutations"
            lines.append(
                f"Task {item.task}: {count} {noun} of a reference solution passed every check "
                "that counts."
            )
    return lines


def lines(records: Records) -> list[str]:
    """The section for the pull request body, empty when there is nothing to say."""
    if records.stale_vetting:
        return [NO_VETTING]
    vetting = records.vetting
    if vetting is None or not vetting.requirements_listed:
        return []
    scored = _scored(records.scoping)
    texts: dict[str, str] = {}
    clauses: dict[str, list[str]] = {}
    for task in vetting.tasks:
        for requirement in task.requirements:
            texts.setdefault(requirement.id, requirement.text)
            clauses.setdefault(requirement.id, []).extend(
                _clause(task.id, check, scored) for check in requirement.checks
            )
    entries = [(name, "; ".join(dict.fromkeys(found))) for name, found in clauses.items()]
    entries += [(item.id, "no check covers it") for item in vetting.uncovered]
    for item in vetting.uncovered:
        texts[item.id] = item.text

    def line(entry: tuple[str, str]) -> str:
        name, said = entry
        text = flagging.clipped(flagging.screened(texts[name], owner=True), MAX_REQUIREMENT)
        return f"- {name} ({prose(text).rstrip('.')}): {said}"

    section = [HEAD, *flagging.capped(entries, line, "requirements")]
    if records.scoping is None:
        section.append(NOT_PROVEN)
    return [*section, *_survivors(vetting)]

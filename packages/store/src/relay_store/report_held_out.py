"""What a report leaves out about held-out checks: the command, log and digests in each check's
record, and the held-out entries of the input index."""

import threading
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any, NamedTuple

from relay_domain.bundle import BundleIndex
from relay_domain.held_out import held_out_prefixes, within
from relay_domain.manifest import RunManifest
from relay_domain.opening import hides, unlogged, unseen_all
from relay_domain.runs import RunRecord
from relay_domain.tasks import AttemptRecord, CandidateRecord, CheckRecord, TaskRecord
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.inputs import Inputs, read_acceptance

REMEMBERED = 256


class Withheld(NamedTuple):
    """The checks whose records are cut down and the directories whose files are not listed.
    Both are None when the run's acceptance manifest cannot be read, which withholds them all."""

    checks: frozenset[str] | None
    prefixes: tuple[str, ...] | None

    def attempt(self, attempt: AttemptRecord) -> dict[str, Any]:
        return {**attempt.model_dump(mode="json"), "checks": self._checks(attempt.checks)}

    def candidate(self, candidate: CandidateRecord | None) -> dict[str, Any] | None:
        if candidate is None:
            return None
        return {**candidate.model_dump(mode="json"), "checks": self._checks(candidate.checks)}

    def task(self, record: TaskRecord | None) -> dict[str, Any] | None:
        if record is None:
            return None
        data = record.model_dump(mode="json")
        carried = record.carried
        if carried is not None:
            hidden = {item.check_id for item in carried.checks if hides(item, self.checks)}
            data["carried"]["checks"] = self._checks(carried.checks)
            data["carried"]["check_fingerprints"] = {
                check_id: digest
                for check_id, digest in carried.check_fingerprints.items()
                if self.checks is not None and check_id not in self.checks | hidden
            }
            # a task's fingerprint covers those of the tasks it depends on
            if hidden or self.checks is None or self.checks:
                del data["carried"]["fingerprint"]
        return data

    def inputs(self, index: BundleIndex) -> dict[str, Any]:
        """The input index without the held-out files. `held_out_files`, there only when some
        are left out, counts them, and is null when they cannot be told apart from the rest."""
        data = index.model_dump(mode="json")
        if self.prefixes is None:
            return {**data, "files": [], "held_out_files": None}
        shown = [
            entry
            for entry in data["files"]
            if not any(within(entry["path"], prefix) for prefix in self.prefixes)
        ]
        left_out = len(data["files"]) - len(shown)
        return {**data, "files": shown, **({"held_out_files": left_out} if left_out else {})}

    def _checks(self, records: Sequence[CheckRecord]) -> list[dict[str, Any]]:
        return [
            {
                **shown.model_dump(mode="json"),
                **({"output_withheld": True} if hides(item, self.checks) else {}),
            }
            for item, shown in zip(records, unseen_all(records, self.checks), strict=True)
        ]


class Memo:
    """What each run withholds, once read. A run's inputs never change, so it holds; a read that
    failed is not remembered."""

    def __init__(self) -> None:
        self._held: OrderedDict[tuple[str, str], Withheld] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str]) -> Withheld | None:
        with self._lock:
            found = self._held.get(key)
            if found is not None:
                self._held.move_to_end(key)
            return found

    def keep(self, key: tuple[str, str], found: Withheld) -> None:
        with self._lock:
            self._held[key] = found
            while len(self._held) > REMEMBERED:
                self._held.popitem(last=False)


def read(inputs: Inputs, run: RunRecord, manifest: RunManifest, memo: Memo | None) -> Withheld:
    """What to leave out of the report of `run`. A store that cannot answer raises."""
    key = (run.run_id, run.input_revision)
    if memo is not None and (known := memo.get(key)) is not None:
        return known
    try:
        acceptance = read_acceptance(inputs, run.input_revision, manifest)
    except StoreUnavailableError:
        raise
    except (StoreError, ValueError, OSError):
        return Withheld(None, None)
    found = Withheld(unlogged(acceptance.checks), held_out_prefixes(acceptance))
    if memo is not None:
        memo.keep(key, found)
    return found


def input_lines(index: dict[str, Any]) -> list[str]:
    """The report's section on the inputs, from an index as `Withheld.inputs` gives it."""
    left_out = index.get("held_out_files", 0)
    if left_out is None:
        note = ["The files are not listed, because the acceptance manifest cannot be read.", ""]
    elif left_out:
        noun = "file is" if left_out == 1 else "files are"
        note = [f"{left_out} held-out {noun} not listed.", ""]
    else:
        note = []
    table = [
        "| File | Bytes | sha256 |",
        "| --- | --- | --- |",
        *(f"| `{file['path']}` | {file['size']} | `{file['sha256']}` |" for file in index["files"]),
        "",
    ]
    return ["## Inputs", "", *([] if left_out is None else table), *note]

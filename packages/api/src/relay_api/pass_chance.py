"""The chance each task of a prepared handoff has of an accepted result, asked of the
classification service before anything is submitted. The route reads and stores nothing, answers
only when RELAY_PASS_CHANCE is set, and keeps each answer per handoff and brief so a repeat does
not ask again."""

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, datetime

from pydantic import Field

from relay_api.advice import ASK_SECONDS, Advisor
from relay_domain.advice import AdviceRecord, NoAdvice, PassChanceReply
from relay_domain.base import Contract
from relay_domain.estimate import ASK_BRIEF_CHARS
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest
from relay_routing.wording import WORDING_VERSION
from relay_store.budget import remaining

FLAG = "RELAY_PASS_CHANCE"
KEPT = 128
NO_RUN = "00000000-0000-0000-0000-000000000000"


class PassChanceRequest(Contract):
    manifest: RunManifest
    brief: str = Field(max_length=ASK_BRIEF_CHARS)


class PassChance:
    def __init__(self, advisor: Advisor, kept: int = KEPT) -> None:
        self._advisor = advisor
        self._limit = kept
        self._kept: OrderedDict[str, PassChanceReply] = OrderedDict()
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "PassChance()"

    def reply(self, manifest: RunManifest, brief: str) -> PassChanceReply:
        """The answer for the handoff, from memory when this handoff and brief were asked before.
        Only an answer is kept: a refusal or a timeout is asked again next time."""
        digest = hashlib.sha256(
            f"{manifest_hash(manifest)}:{hashlib.sha256(brief.encode()).hexdigest()}".encode()
        ).hexdigest()
        with self._lock:
            found = self._kept.get(digest)
            if found is not None:
                self._kept.move_to_end(digest)
                return found.model_copy(update={"cached": True})
        record = self._ask(manifest, brief)
        reply = PassChanceReply.of(record)
        if record.reason is None:
            with self._lock:
                self._kept[digest] = reply
                while len(self._kept) > self._limit:
                    self._kept.popitem(last=False)
        return reply

    def _ask(self, manifest: RunManifest, brief: str) -> AdviceRecord:
        left = remaining()
        if left is not None and left < ASK_SECONDS:
            return AdviceRecord(
                schema_version="1.0",
                run_id=NO_RUN,
                asked_at=datetime.now(UTC),
                wording_version=WORDING_VERSION,
                reason=NoAdvice.DEADLINE,
            )
        return self._advisor.advise(
            NO_RUN, manifest.source.repository, lambda: (manifest, brief.encode())
        )


def make_pass_chance(environ: Mapping[str, str], advisor: Advisor) -> PassChance | None:
    """The route's state when RELAY_PASS_CHANCE is 1 or true, else None, and the route refuses."""
    if environ.get(FLAG, "").strip().lower() not in ("1", "true"):
        return None
    return PassChance(advisor)

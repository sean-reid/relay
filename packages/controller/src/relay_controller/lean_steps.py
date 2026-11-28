"""What the four Lean adapters mean: the two steps they share, and what each step's result says.

`lean_build` is the build step. The other three read one verify step that runs on the module
the build produced. Every line a worker may read is chosen here from a fixed vocabulary.
"""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from relay_domain.acceptance import LEAN_ADAPTERS, CheckAdapter, CheckDefinition, CheckOutcome

STANDARD_AXIOMS = ("propext", "Classical.choice", "Quot.sound")
MESSAGE_LINES = 40
MESSAGE_CHARS = 2000
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
DROPPED = {"Cc", "Cf", "Zl", "Zp"}
AXIOM_NAMES = {"sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler", "other"}
CHALLENGE_LINES = {
    ("imports", "not_allowed"): "imports: not allowed",
    ("kind", "not_a_theorem"): "kind: not a theorem",
    ("statement", "changed"): "statement: changed",
    ("declarations", "changed"): "declarations: changed",
}

Result = tuple[CheckOutcome, int | None, str]


class Ended(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed out"
    OUT_OF_MEMORY = "out of memory"
    BROKEN = "broken"


@dataclass(frozen=True)
class Step:
    """How one container ended. `detail` is a line the worker may read; `status` is the exit
    status, or None when the timeout killed the container."""

    ended: Ended
    status: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class Plan:
    """The two steps a task's Lean checks share, read off the checks themselves."""

    proof_file: str
    environment: str
    build_seconds: int
    verify_seconds: int
    allowed_axioms: tuple[str, ...]
    challenge: CheckDefinition


def shared_steps(definitions: Sequence[CheckDefinition]) -> Plan | None:
    """The shared steps for `definitions`, all Lean checks of one task; None without a challenge.

    The build runs for as long as `lean_build` allows, or the challenge when it is not
    declared; the verify step for as long as the longest of the other three.
    """
    lean = [item for item in definitions if item.adapter in LEAN_ADAPTERS]
    challenge = next((i for i in lean if i.adapter is CheckAdapter.LEAN_CHALLENGE), None)
    if challenge is None:
        return None
    build = next((item for item in lean if item.adapter is CheckAdapter.LEAN_BUILD), challenge)
    axioms = next((item for item in lean if item.adapter is CheckAdapter.LEAN_AXIOMS), None)
    verifying = [item for item in lean if item.adapter is not CheckAdapter.LEAN_BUILD]
    return Plan(
        proof_file=str(challenge.proof_file),
        environment=challenge.environment,
        build_seconds=build.timeout_seconds,
        verify_seconds=max(item.timeout_seconds for item in verifying),
        allowed_axioms=axioms.allowed_axioms if axioms else STANDARD_AXIOMS,
        challenge=challenge,
    )


def clip_messages(data: bytes) -> str:
    """The compiler's messages as a worker may read them: no escapes, no controls, clipped."""
    text = ANSI.sub("", data.decode(errors="replace"))
    kept = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in DROPPED)
    lines = kept.strip().splitlines()
    shown = "\n".join(lines[:MESSAGE_LINES])[:MESSAGE_CHARS]
    return shown + ("\n..." if len(lines) > MESSAGE_LINES or len(shown) < len(kept.strip()) else "")


def parse_verdict(text: str) -> dict[str, str] | None:
    """The verify step's result lines, or None unless there is exactly one valid line per key."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key in found or not _known(key, value):
            return None
        found[key] = value
    return (
        found
        if set(found) == {"imports", "kind", "statement", "declarations", "axioms", "kernel"}
        else None
    )


def _known(key: str, value: str) -> bool:
    if key == "axioms":
        return value == "ok" or (bool(value) and set(value.split(",")) <= AXIOM_NAMES)
    if key == "kernel":
        return value in ("ok", "rejected")
    return value == "ok" or (key, value) in CHALLENGE_LINES


def _from_build(build: Step, log: bytes) -> Result:
    if build.ended is Ended.PASSED:
        return CheckOutcome.PASSED, 0, ""
    if build.ended is Ended.TIMED_OUT:
        return CheckOutcome.INCONCLUSIVE, None, build.detail
    if build.ended is Ended.BROKEN:
        return CheckOutcome.ENVIRONMENT_ERROR, build.status, build.detail
    messages = "" if build.ended is Ended.OUT_OF_MEMORY else clip_messages(log)
    return CheckOutcome.FAILED, build.status, "\n".join(filter(None, [build.detail, messages]))


def _failing(adapter: CheckAdapter, verdict: Mapping[str, str]) -> list[str]:
    if adapter is CheckAdapter.LEAN_CHALLENGE:
        keys = ("imports", "kind", "statement", "declarations")
        return [CHALLENGE_LINES[(key, verdict[key])] for key in keys if verdict[key] != "ok"]
    if adapter is CheckAdapter.LEAN_AXIOMS:
        names = verdict["axioms"].replace(",", ", ")
        return [] if verdict["axioms"] == "ok" else [f"axioms: {names}"]
    return [] if verdict["kernel"] == "ok" else ["kernel: rejected"]


def _from_verify(adapter: CheckAdapter, verify: Step, verdict: Mapping[str, str]) -> Result:
    failing = _failing(adapter, verdict)
    if not failing:
        return CheckOutcome.PASSED, 0, ""
    return CheckOutcome.FAILED, verify.status, "\n".join(failing)


def results(
    definitions: Sequence[CheckDefinition],
    build: Step,
    build_log: bytes,
    verify: Step | None,
    verdict: Mapping[str, str] | None,
) -> dict[str, Result]:
    """Each Lean check's own result, by check id.

    `verify` is None when the build did not pass, so nothing was verified.
    """
    found: dict[str, Result] = {}
    for item in definitions:
        if item.adapter is CheckAdapter.LEAN_BUILD:
            found[item.id] = _from_build(build, build_log)
        elif verify is None:
            found[item.id] = (CheckOutcome.NOT_RUN, None, "the build did not pass")
        elif verdict is not None:
            found[item.id] = _from_verify(item.adapter, verify, verdict)
        elif verify.ended is Ended.TIMED_OUT:
            found[item.id] = (CheckOutcome.INCONCLUSIVE, None, verify.detail)
        elif verify.ended is Ended.BROKEN:
            found[item.id] = (CheckOutcome.ENVIRONMENT_ERROR, verify.status, verify.detail)
        else:
            found[item.id] = (CheckOutcome.FAILED, verify.status, "module: unreadable")
    return found

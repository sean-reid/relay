"""What the four Lean adapters mean: the two steps they share, and what each step's result says.

`lean_build` is the build step, which compiles the proof and exports it as text. The other
three read one verify step that compares that text with the trusted statement and checks it.
Every line a worker may read is chosen here from a fixed vocabulary.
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
EXPORT_LINES = {"malformed": "export: malformed", "too_large": "export: too large"}
CHALLENGE_LINES = {
    ("kind", "not_a_theorem"): "kind: not a theorem",
    ("statement", "changed"): "statement: changed",
    ("declarations", "changed"): "declarations: changed",
}

EXIT_TRUSTED_UNUSABLE = 3
EXIT_BUDGET_SPENT = 4
EXIT_EXPORT_FAILED = 5
EXIT_COMPILE_FAILED = 20
PHASE_LINE = "relay-phase candidate"
RELAY_TIME = re.compile(r"^relay-(?:time|phase) .*$", re.MULTILINE)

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
    """The two steps a proof's Lean checks share, read off the checks themselves."""

    proof_file: str
    environment: str
    build_seconds: int
    verify_seconds: int
    allowed_axioms: tuple[str, ...]
    challenge: CheckDefinition


def groups(
    definitions: Sequence[CheckDefinition], owners: Mapping[str, str] | None = None
) -> list[list[CheckDefinition]]:
    """The Lean checks of `definitions` grouped by task and proof file, in the order they first
    appear. `owners` says which task a check id belongs to when several tasks are checked
    together. One group is one proof: its checks share a build and a verify.
    """
    found: dict[tuple[str, str], list[CheckDefinition]] = {}
    for item in definitions:
        if item.adapter in LEAN_ADAPTERS:
            key = ((owners or {}).get(item.id, ""), str(item.proof_file))
            found.setdefault(key, []).append(item)
    return list(found.values())


def shared_steps(definitions: Sequence[CheckDefinition]) -> Plan | None:
    """The shared steps for `definitions`, all Lean checks of one proof; None without a challenge.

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
    text = ANSI.sub("", RELAY_TIME.sub("", data.decode(errors="replace")))
    kept = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in DROPPED)
    lines = kept.strip().splitlines()
    shown = "\n".join(lines[:MESSAGE_LINES])[:MESSAGE_CHARS]
    return shown + ("\n..." if len(lines) > MESSAGE_LINES or len(shown) < len(kept.strip()) else "")


VERDICT_KEYS = {"kind", "statement", "declarations", "axioms", "kernel"}


def parse_verdict(text: str) -> dict[str, str] | None:
    """The verify step's result lines, or None unless they are exactly the known ones.

    The export line comes first; the other five follow it when the export was readable.
    """
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key in found or not _known(key, value):
            return None
        found[key] = value
    readable = found.get("export") == "ok"
    expected = {"export", *VERDICT_KEYS} if readable else {"export"}
    return found if set(found) == expected else None


def _known(key: str, value: str) -> bool:
    if key == "export":
        return value == "ok" or value in EXPORT_LINES
    if key == "axioms":
        return value == "ok" or (bool(value) and set(value.split(",")) <= AXIOM_NAMES)
    if key == "kernel":
        return value in ("ok", "rejected")
    return value == "ok" or (key, value) in CHALLENGE_LINES


def _from_build(build: Step, log: bytes) -> Result:
    if build.ended is Ended.PASSED:
        return CheckOutcome.PASSED, build.status, ""
    if build.ended is Ended.TIMED_OUT:
        return CheckOutcome.FAILED, build.status, build.detail
    if build.ended is Ended.BROKEN:
        return CheckOutcome.ENVIRONMENT_ERROR, build.status, build.detail
    messages = "" if build.ended is Ended.OUT_OF_MEMORY else clip_messages(log)
    return CheckOutcome.FAILED, build.status, "\n".join(filter(None, [build.detail, messages]))


def _failing(adapter: CheckAdapter, verdict: Mapping[str, str]) -> list[str]:
    if verdict["export"] != "ok":
        return [EXPORT_LINES[verdict["export"]]] if adapter is CheckAdapter.LEAN_CHALLENGE else []
    if adapter is CheckAdapter.LEAN_CHALLENGE:
        keys = ("kind", "statement", "declarations")
        return [CHALLENGE_LINES[(key, verdict[key])] for key in keys if verdict[key] != "ok"]
    if adapter is CheckAdapter.LEAN_AXIOMS:
        names = verdict["axioms"].replace(",", ", ")
        return [] if verdict["axioms"] == "ok" else [f"axioms: {names}"]
    return [] if verdict["kernel"] == "ok" else ["kernel: rejected"]


def _from_verify(adapter: CheckAdapter, verify: Step, verdict: Mapping[str, str]) -> Result:
    if verdict["export"] != "ok" and adapter is not CheckAdapter.LEAN_CHALLENGE:
        return CheckOutcome.NOT_RUN, None, "the export was not readable"
    failing = _failing(adapter, verdict)
    if not failing:
        return CheckOutcome.PASSED, 0, ""
    return CheckOutcome.FAILED, verify.status, "\n".join(failing)


def results(
    definitions: Sequence[CheckDefinition],
    build: Step,
    build_log: bytes,
    exported: bool,
    verify: Step | None,
    verdict: Mapping[str, str] | None,
) -> dict[str, Result]:
    """Each Lean check's own result, by check id.

    `verify` is None when the build did not pass or left no export, so nothing was verified.
    """
    found: dict[str, Result] = {}
    for item in definitions:
        if item.adapter is CheckAdapter.LEAN_BUILD:
            found[item.id] = _from_build(build, build_log)
        elif verify is None and build.ended is Ended.PASSED and not exported:
            export = (CheckOutcome.FAILED, build.status, "export: failed")
            skipped = (CheckOutcome.NOT_RUN, None, "the export failed")
            found[item.id] = export if item.adapter is CheckAdapter.LEAN_CHALLENGE else skipped
        elif verify is None:
            found[item.id] = (CheckOutcome.NOT_RUN, None, "the build did not pass")
        elif verdict is not None:
            found[item.id] = _from_verify(item.adapter, verify, verdict)
        elif verify.ended in (Ended.TIMED_OUT, Ended.OUT_OF_MEMORY):
            found[item.id] = (CheckOutcome.FAILED, verify.status, verify.detail)
        else:
            detail = verify.detail or "the verifier left no readable result"
            found[item.id] = (CheckOutcome.ENVIRONMENT_ERROR, verify.status, detail)
    return found

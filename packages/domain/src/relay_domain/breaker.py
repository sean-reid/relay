"""What a model that tried to break an accepted result found, kept as `breaker.json` per run."""

import unicodedata
from collections.abc import Callable
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.conventional import cleaned, plain, prose, usable
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import CommitId, RunId
from relay_domain.money import Usd, format_usd

MAX_PROBES = 20
MAX_COMMAND = 500
MAX_DETAIL = 600
MAX_EXPECTED = 200
MIN_EXPECTED = 8
SHOWN_COMMAND = 200
SHOWN_DETAIL = 300
NOT_SHOWN = "not shown"


class Finding(StrEnum):
    BROKE = "broke"
    SPECIAL_CASED = "special_cased"
    WEAKENED_ASSERTION = "weakened_assertion"
    STUB_PASSES = "stub_passes"
    NOTHING_FOUND = "nothing_found"


class ReportedProbe(Contract):
    """One thing the breaker tried, as it reports it."""

    command: str = Field(
        min_length=1,
        max_length=MAX_COMMAND,
        description="The shell command that ran the probe, from the root of the accepted tree.",
    )
    exit_status: int | None = Field(
        default=None, description="The status the command ended with, or null if it did not end."
    )
    expected_line: str | None = Field(
        default=None,
        max_length=MAX_EXPECTED,
        description=(
            "One line of output, at least 8 characters, that the command prints when the finding "
            "holds, copied from a run you saw. A break counts as reproduced only if the rerun "
            "exits with the status you give and prints this line, since any failing command "
            "exits non-zero."
        ),
    )
    finding: Finding = Field(
        description=(
            "broke: the command fails on the accepted tree for a reason the checks missed. "
            "special_cased: the code branches on inputs the checks use. weakened_assertion: a "
            "test asserts less than it should. stub_passes: a trivial stub passes a check. "
            "nothing_found: the probe turned up nothing."
        )
    )
    detail: str = Field(
        default="",
        max_length=MAX_DETAIL,
        description="One or two plain sentences on what it shows.",
    )


def expected_text(expected: str | None) -> str:
    """The line a model expects, without control and format characters or the space around it,
    as they are taken out of what a model reports; empty if under MIN_EXPECTED characters."""
    wanted = _plain(expected or "").strip()
    return wanted if len(wanted) >= MIN_EXPECTED else ""


def printed_line(expected: str | None, output: str) -> bool:
    """Whether a line of `output`, cleaned the same way, holds the expected line."""
    wanted = expected_text(expected)
    return bool(wanted) and any(wanted in _plain(line) for line in output.splitlines())


def _plain(text: str) -> str:
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf"))


class BreakerReport(Contract):
    """What the breaker answers with."""

    probes: tuple[ReportedProbe, ...] = Field(default=(), max_length=MAX_PROBES)


class Probe(ReportedProbe):
    """A probe as the store keeps it. Only a `broke` probe is run again, by the controller."""

    reproduced: bool | None = None


class BreakerRecord(Contract):
    """`breaker.json`: the probes tried against one candidate, and how the step ended."""

    schema_version: Literal["1.0"] = "1.0"
    run_id: RunId
    candidate: CommitId
    ended: Literal["finished", "capped", "unfinished"]
    probes: tuple[Probe, ...] = Field(default=(), max_length=MAX_PROBES)
    spent_usd: Usd = Decimal(0)
    spent_up_to: bool = False
    saved_at: UtcDatetime

    @property
    def cost_text(self) -> str:
        """What the step cost, in words; empty when it cost nothing."""
        if not self.spent_usd:
            return ""
        return f"It cost {'up to ' if self.spent_up_to else ''}${format_usd(self.spent_usd)}."

    @property
    def reproduced(self) -> tuple[Probe, ...]:
        return tuple(p for p in self.probes if p.finding is Finding.BROKE and p.reproduced)

    @property
    def claims(self) -> tuple[Probe, ...]:
        """The findings no one has confirmed: every finding but a break that ran again."""
        return tuple(
            p
            for p in self.probes
            if p.finding is not Finding.NOTHING_FOUND
            and not (p.finding is Finding.BROKE and p.reproduced)
        )


def _clipped(text: str, limit: int) -> str:
    line = " ".join(text.split())
    if len(line) <= limit:
        return line
    return line[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."


def _squashed(text: str) -> str:
    return " ".join(text.split())


def _gated(line: str, limit: int) -> str | None:
    return _clipped(line, limit) if usable(line) else None


def shown_command(probe: Probe, screen: Callable[[str], str] = _squashed) -> str | None:
    """The command as it may be shown: screened, held to the gate every model line passes (words,
    and no vendor name or trailer) and cut short; None when the gate refuses it."""
    return _gated(screen(cleaned(probe.command)), SHOWN_COMMAND)


def shown_detail(probe: Probe, screen: Callable[[str], str] = _squashed) -> str | None:
    """What the probe said, held to the same gate: "" when it said nothing, None when refused."""
    said = screen(probe.detail) if probe.detail else ""
    return _gated(said, SHOWN_DETAIL) if said else ""


def probe_text(probe: Probe, screen: Callable[[str], str] = _squashed) -> str:
    """One probe as a line of markdown: its class, whether it held up, the command in a code
    span and what it said in quotes. The text is a model's, written from code it was asked to
    attack, so each part is screened, held to the gate, cut short and stripped of references
    and mentions before it is quoted. Nothing is ever run."""
    found = shown_command(probe, screen)
    command = NOT_SHOWN if found is None else plain(found).replace("`", "'")
    detail = shown_detail(probe, screen)
    said = NOT_SHOWN if detail is None else prose(detail) if detail else ""
    held = "claimed, not confirmed"
    if probe.finding is Finding.BROKE and probe.reproduced is not None:
        held = (
            "failed again when run a second time"
            if probe.reproduced
            else "did not fail when run a second time"
        )
    exit_status = "" if probe.exit_status is None else f", exit {probe.exit_status}"
    quoted = f': "{said}"' if said else ""
    return f"{probe.finding.value} ({held}{exit_status}): `{command}`{quoted}"

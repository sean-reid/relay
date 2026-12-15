"""What `relay-controller vet --wrong-implementations` records: wrong implementations a cheap
model wrote for a task, and which checks of the task rejected each."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from relay_domain.base import Contract
from relay_domain.identifiers import Slug
from relay_domain.money import Usd
from relay_domain.proof import Rejects

MAX_WRONG = 8
MAX_CHECKS = 50
MAX_FILES = 10
MAX_PATH_CHARS = 120
Line = Annotated[str, StringConstraints(max_length=300, pattern=r"^[^\x00-\x1f\x7f]*$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=80, pattern=r"^[a-z0-9-]+$")]
Verdict = Literal["rejected", "read_it", "inconclusive", "not_made"]
Stopped = Literal["none", "cap", "interrupted"]
CheckIds = Annotated[tuple[Slug, ...], Field(max_length=MAX_CHECKS)]


class WrongImplementation(Contract):
    """One attempt at a wrong implementation. `claim` is the flaw the model was asked to write;
    `diff` is where the change against the pinned commit is kept. The checks that failed as
    tests are `rejected_by`, the ones that passed are `passed_by`, and the rest, which broke
    some other way or did not conclude, are `errored_by`."""

    label: Label
    claim: Line
    made: bool
    detail: Line = ""
    files: Annotated[
        tuple[Annotated[str, Field(max_length=MAX_PATH_CHARS)], ...], Field(max_length=MAX_FILES)
    ] = ()
    more_files: int = Field(default=0, ge=0)
    diff: Annotated[str, Field(max_length=500)] | None = None
    turns: int = Field(default=0, ge=0)
    spent_usd: Usd = Decimal("0")
    estimated: bool = False
    rejected_by: CheckIds = ()
    passed_by: CheckIds = ()
    errored_by: CheckIds = ()

    @model_validator(mode="after")
    def _shape(self) -> Self:
        listed = [*self.rejected_by, *self.passed_by, *self.errored_by]
        if len(set(listed)) != len(listed):
            raise ValueError(f"{self.label} lists a check twice")
        if not self.made and (listed or self.files or self.diff or self.more_files):
            raise ValueError(f"{self.label} was not made, so no check ran on it")
        if self.made and not listed:
            raise ValueError(f"{self.label} was made but no check ran on it")
        return self

    @property
    def verdict(self) -> Verdict:
        """`rejected` when some check failed on it as a test; `read_it` when every check passed
        it, which may mean it is not wrong; otherwise `inconclusive`."""
        if not self.made:
            return "not_made"
        if self.rejected_by:
            return "rejected"
        if self.passed_by and not self.errored_by:
            return "read_it"
        return "inconclusive"


class WrongCheck(Contract):
    """How a check fared against the wrong implementations some check rejected."""

    id: Slug
    guard: bool
    rejects: Rejects


def tally(
    implementations: Sequence[WrongImplementation], guards: frozenset[str]
) -> tuple[WrongCheck, ...]:
    """Each check's count over the implementations that some check rejected, which are the ones
    known to be wrong. An implementation every check passed is not counted: it may be right."""
    known = [item for item in implementations if item.verdict == "rejected"]
    names: list[str] = []
    for item in known:
        for name in (*item.rejected_by, *item.passed_by, *item.errored_by):
            if name not in names:
                names.append(name)
    found = []
    for name in names:
        accepted = tuple(item.label for item in known if name in item.passed_by)
        rejected = sum(name in item.rejected_by for item in known)
        errored = sum(name in item.errored_by for item in known)
        found.append(
            WrongCheck(
                id=name,
                guard=name in guards,
                rejects=Rejects(
                    rejected=rejected,
                    errored=errored,
                    not_run=len(known) - rejected - errored - len(accepted),
                    total=len(known),
                    accepted=accepted,
                ),
            )
        )
    return tuple(found)


class WrongTask(Contract):
    """The wrong implementations tried for one task. `key` names what they were made from, so a
    later vet can tell the result still stands; `limit_usd` is the spend cap the run had."""

    task: Slug
    key: str = Field(max_length=64)
    limit_usd: Usd
    stopped: Stopped = "none"
    implementations: tuple[WrongImplementation, ...] = Field(max_length=MAX_WRONG)
    checks: tuple[WrongCheck, ...] = Field(default=(), max_length=MAX_CHECKS)

    @model_validator(mode="after")
    def _agree(self) -> Self:
        labels = [item.label for item in self.implementations]
        if len(set(labels)) != len(labels):
            raise ValueError(f"task {self.task} lists an implementation twice")
        guards = frozenset(item.id for item in self.checks if item.guard)
        if self.checks != tally(self.implementations, guards):
            raise ValueError(f"task {self.task}: the per-check counts do not match the attempts")
        return self

    @property
    def spent_usd(self) -> Decimal:
        return sum((item.spent_usd for item in self.implementations), Decimal("0"))

    @property
    def estimated(self) -> bool:
        """Whether some attempt's spend is its limit, counted because it was not settled."""
        return any(item.estimated for item in self.implementations)

    @property
    def weak(self) -> tuple[WrongCheck, ...]:
        """The checks that fail now that passed an implementation another check rejected."""
        return tuple(item for item in self.checks if not item.guard and item.rejects.accepted)

    @property
    def unproven(self) -> WrongImplementation | None:
        """An implementation some check rejected that passed every check but the guards, so no
        check that fails now holds the task to anything."""
        proving = {item.id for item in self.checks if not item.guard}
        if not proving:
            return None
        return next(
            (
                item
                for item in self.implementations
                if item.verdict == "rejected" and proving <= set(item.passed_by)
            ),
            None,
        )

    @property
    def read(self) -> tuple[WrongImplementation, ...]:
        """The implementations that passed every check, for the owner to read."""
        return tuple(item for item in self.implementations if item.verdict == "read_it")


def wrong_flags(found: WrongTask, base: str = "") -> list[str]:
    """The sentences that say what the wrong implementations found wanting. A diff is named
    under `base` when one is given."""
    who = f"task {found.task}"
    lines = []
    stopped = {"cap": "stopped at the spend cap", "interrupted": "was interrupted"}
    if found.stopped != "none":
        lines.append(
            f"{who}: the search for wrong implementations {stopped[found.stopped]} after "
            f"{len(found.implementations)} attempts and {'up to ' if found.estimated else ''}"
            f"${found.spent_usd}"
        )
    by_label = {item.label: item for item in found.implementations}
    for check in found.weak:
        first = by_label[check.rejects.accepted[0]]
        lines.append(
            f"{who}: check {check.id} passes {first.label} ({first.claim}) that "
            f"{first.rejected_by[0]} rejects, so it reads WEAK"
        )
    sole = found.unproven
    if sole is not None:
        lines.append(
            f"{who}: {sole.label} ({sole.claim}) passes every check that fails now, "
            "so the task reads UNPROVEN"
        )
    lines += [
        f"{who}: {item.label} ({item.claim}) passed every check: read it"
        + (
            f", diff at {base + '/' if base else ''}{item.diff}"
            if item.diff
            else ", no diff was kept"
        )
        for item in found.read
    ]
    return lines

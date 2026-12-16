"""Reading a model's proposed mutations and dropping the ones that cannot run, without a model."""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

MIN_RULE_CHARS = 12
FENCE = re.compile(r"^```[a-z]*\s*\n(.*?)\n```\s*$", re.DOTALL)


@dataclass(frozen=True)
class Proposal:
    """One edit: `old` occurs once in `file` and `new` replaces it, breaking the sentence `rule`."""

    file: str
    old: str
    new: str
    rule: str


@dataclass
class Validated:
    """The proposals that can run, in order, and how many were dropped for each reason."""

    kept: list[Proposal] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)

    def drop(self, reason: str) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1


def collapse(text: str) -> str:
    return " ".join(text.split())


def parse(reply: str) -> list[object] | None:
    """The list the reply holds, or None when it holds no JSON list. A reply may wrap the list
    in a code fence or in an object under `mutations`."""
    text = reply.strip()
    fenced = FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    try:
        found = json.loads(text)
    except ValueError:
        return None
    if isinstance(found, dict):
        found = found.get("mutations")
    return found if isinstance(found, list) else None


def _fields(item: object) -> Proposal | None:
    if not isinstance(item, dict):
        return None
    file, old, new, rule = (item.get(name) for name in ("file", "old", "new", "rule"))
    if not (
        isinstance(file, str)
        and isinstance(old, str)
        and isinstance(new, str)
        and isinstance(rule, str)
    ):
        return None
    if not file or not old or not collapse(rule):
        return None
    return Proposal(file, old, new, rule)


def validate(
    items: Sequence[object],
    text_of: Callable[[str], str | None],
    writable: Callable[[str], bool],
    sources: Sequence[str],
) -> Validated:
    """Keep each item whose file is one the task may write and `text_of` can read, whose `old`
    occurs exactly once there, whose `new` differs, and whose rule appears in one of `sources`
    once whitespace is collapsed. Every other item is dropped under one reason: `malformed`,
    `out_of_scope`, `not_found`, `ambiguous`, `unchanged`, `unquoted` or `repeated`."""
    collapsed = [collapse(source) for source in sources]
    found = Validated()
    seen: set[tuple[str, str, str]] = set()
    for item in items:
        proposal = _fields(item)
        if proposal is None:
            found.drop("malformed")
            continue
        text = text_of(proposal.file) if writable(proposal.file) else None
        if text is None:
            found.drop("out_of_scope")
            continue
        occurrences = text.count(proposal.old)
        if occurrences == 0:
            found.drop("not_found")
        elif occurrences > 1:
            found.drop("ambiguous")
        elif proposal.new == proposal.old:
            found.drop("unchanged")
        elif not _quoted(proposal.rule, collapsed):
            found.drop("unquoted")
        elif (proposal.file, proposal.old, proposal.new) in seen:
            found.drop("repeated")
        else:
            seen.add((proposal.file, proposal.old, proposal.new))
            found.kept.append(proposal)
    return found


def _quoted(rule: str, collapsed: Sequence[str]) -> bool:
    said = collapse(rule)
    return len(said) >= MIN_RULE_CHARS and any(said in source for source in collapsed)

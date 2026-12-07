"""The titles and bodies of the pull requests of a run that lands in steps.

Every word comes from ids, manifest titles, the owner's own title and description, states and
urls, except the sentences on flagged decisions, which are clipped and screened.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from relay_domain.conventional import ChangeType, prose, shared_type, subject
from relay_domain.stacking import MilestoneRecord, MilestoneState, integration_branch
from relay_publish.flagging import Flag, sentences
from relay_publish.pulltext import rendered_description, rendered_title

EMPTY = "empty"
STATE_WORDS = {
    MilestoneState.MERGED.value: "merged",
    MilestoneState.PUBLISHED.value: "open",
    MilestoneState.CHECKED.value: "next",
    MilestoneState.BUILT.value: "waiting",
    MilestoneState.PENDING.value: "waiting",
    MilestoneState.FAILED.value: "failed, see the run",
    EMPTY: "adds nothing, already in the branch",
}


@dataclass(frozen=True)
class MilestoneText:
    """A milestone as the manifest names it."""

    id: str
    title: str
    change_type: ChangeType = ChangeType.FEAT
    flagged: tuple[Flag, ...] = ()


@dataclass(frozen=True)
class LandingText:
    """What the run did, in one line, and its milestones in landing order.

    The owner's `title` and `description`, when the handoff has them, name the index pull request
    in place of the summary.
    """

    summary: str
    milestones: tuple[MilestoneText, ...]
    title: str | None = None
    description: str | None = None


def milestone_title(milestone: MilestoneText) -> str:
    return subject(milestone.change_type, milestone.title) or (
        f"{milestone.change_type.value}: milestone {milestone.id}"
    )


def _note(milestone: MilestoneText) -> list[str]:
    found = sentences(milestone.flagged)
    return [*found, ""] if found else []


def milestone_body(run_id: str, milestone: MilestoneText) -> str:
    return "\n".join(
        [
            f"Milestone `{milestone.id}` of run `{run_id[:8]}`: "
            f"{prose(milestone.title.rstrip('. '))}.",
            "",
            f"It goes into `{integration_branch(run_id)}`, not the run's base. relay lands it by "
            "pushing the merged commit, so nobody merges it here.",
            "",
            *_note(milestone),
        ]
    )


def index_title(run_id: str, text: LandingText) -> str:
    if owner := rendered_title(text.title):
        return owner
    change = shared_type([milestone.change_type for milestone in text.milestones])
    named = subject(change, text.summary)
    if named:
        return named
    count = len(text.milestones)
    noun = "milestone" if count == 1 else "milestones"
    return f"{change.value}: {count} {noun} from run {run_id[:8]}"


def index_body(
    run_id: str,
    text: LandingText,
    records: Sequence[MilestoneRecord],
    empty: frozenset[str] = frozenset(),
    earlier: str | None = None,
) -> str:
    """The same text for the same input, so an unchanged index is never edited."""
    by_id = {record.milestone_id: record for record in records}
    count = len(text.milestones)
    noun = "step" if count == 1 else "steps"
    lines = [
        rendered_description(text.description) or f"{prose(text.summary.rstrip('. '))}.",
        "",
        f"This run lands in {count} {noun}, one pull request per milestone into "
        f"`{integration_branch(run_id)}`. Merge this pull request with a merge commit, "
        "not a squash or a rebase, so each milestone stays its own commit.",
        "",
    ]
    if earlier:
        lines += [
            f"The index pull request {earlier} was closed before every milestone landed. "
            "This one holds what landed after it.",
            "",
        ]
    lines += ["The steps, in the order they land:", ""]
    for milestone in text.milestones:
        lines.append(_line(milestone, by_id.get(milestone.id), milestone.id in empty))
    lines.append("")
    return "\n".join(lines)


def same_body(live: str, wanted: str, ignore: Sequence[str] = ()) -> bool:
    """Whether two bodies match with line endings and trailing whitespace set aside.

    The lines of the milestones in `ignore` are left out of the comparison.
    """
    marks = tuple(f"- `{name}`: " for name in ignore)

    def lines(body: str) -> list[str]:
        kept = body.replace("\r\n", "\n").rstrip().splitlines()
        return [line.rstrip() for line in kept if not (marks and line.startswith(marks))]

    return lines(live) == lines(wanted)


def _line(milestone: MilestoneText, record: MilestoneRecord | None, empty: bool) -> str:
    state = EMPTY if empty else (record.state.value if record else MilestoneState.PENDING.value)
    line = f"- `{milestone.id}`: {prose(milestone.title)}, {STATE_WORDS[state]}"
    if record is not None and record.pull_request is not None and not empty:
        line += f", {record.pull_request.url}"
    return line

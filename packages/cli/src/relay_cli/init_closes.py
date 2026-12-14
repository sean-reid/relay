"""The issues a handoff's pull request closes, checked against the handoff's own repository."""

from relay_domain.worksource import ISSUE_REF


def closing_issues(
    closes: tuple[int | str, ...], repository: str
) -> tuple[tuple[int, ...], list[str]]:
    """The issue numbers `closes` names, and a reason for each entry that is not one of `repository`.

    An entry is a number or OWNER/NAME#N. A pull request can only close issues of its own
    repository, so an entry naming another one is refused.
    """
    numbers: list[int] = []
    problems: list[str] = []
    for entry in closes:
        if isinstance(entry, int):
            numbers.append(entry)
            continue
        found = ISSUE_REF.fullmatch(entry)
        if found is None:
            problems.append(f"closes entry {entry!r} is not an issue number or OWNER/NAME#N")
        elif found["repo"].lower() != repository.lower():
            problems.append(
                f"closes names {entry}, but this handoff is for {repository} "
                "and a pull request can only close issues of its own repository"
            )
        else:
            numbers.append(int(found["number"]))
    if len(set(numbers)) != len(numbers):
        problems.append("closes lists an issue twice")
    return tuple(numbers), problems

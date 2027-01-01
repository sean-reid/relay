"""A deploy never moves AWS back to an older commit unless the owner asks."""

from collections.abc import Mapping
from typing import Any

from relay_cloud import ancestry, commits, sentences, worker_release
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.parts import FUNCTIONS
from relay_cloud.source import Source
from relay_domain.commandline import from_checkout

AGAIN = from_checkout("cloud update")


def known(
    records: Mapping[str, str | None], names: Mapping[str, str], release_now: str | None
) -> dict[str, list[str]]:
    """Every commit the install says it runs, with the parts that say it."""
    found: dict[str, list[str]] = {}
    for part in FUNCTIONS:
        commit = records.get(part.resource)
        if commit and part.resource in names:
            found.setdefault(commit, []).append(part.label)
    if release_now:
        found.setdefault(release_now, []).append("worker release")
    return found


def require_forward(
    source: Source,
    env: Mapping[str, str],
    known: Mapping[str, list[str]],
    head: str,
    allow_older: bool,
    versions: Mapping[str, str],
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    """Refuses to go back from any commit the install holds. With --allow-older it returns the
    parts that go back, and those whose commit this source does not hold, as (part, commit)."""
    back: list[tuple[str, str]] = []
    unsure: list[tuple[str, str]] = []
    for commit, labels in known.items():
        found = source.relation(env, commit, head)
        if found in (ancestry.SAME, ancestry.NEWER):
            continue
        who = " and ".join(labels)
        if not allow_older:
            _refuse(source, env, found, who, commit, head, versions.get(commit))
        (unsure if found == ancestry.UNKNOWN else back).extend((label, commit) for label in labels)
    return tuple(back), tuple(unsure)


def _refuse(
    source: Source,
    env: Mapping[str, str],
    found: str,
    who: str,
    commit: str,
    head: str,
    version: str | None,
) -> None:
    older = f"{AGAIN} --allow-older"
    if source.installed:
        raise CloudError(sentences.behind_install(who, commit, version, head, older))
    again = f"To go to {head[:12]} anyway, run `{older}`."
    if found == ancestry.UNKNOWN:
        shallow = ancestry.is_shallow(source.root, env)
        hint = "git fetch --unshallow" if shallow else "git fetch"
        raise CloudError(
            f"The {who} runs {commit[:12]}, which this checkout does not hold, so I can't "
            f"tell whether {head[:12]} is newer. I changed nothing. Fetch it with "
            f"`{hint}` and run `{AGAIN}` again. {again}"
        )
    how = "older than" if found == ancestry.OLDER else "on another line from"
    raise CloudError(
        f"This checkout is at {head[:12]}, which is {how} {commit[:12]}, which the {who} "
        f"runs. I changed nothing. Check out a commit that contains {commit[:12]}. {again}"
    )


def require_not_older(
    connection: Connection,
    source: Source,
    env: Mapping[str, str],
    bucket: str,
    account: str,
    names: Mapping[str, str],
    head: str,
    ssm: Any | None,
    *,
    allow_older: bool = False,
) -> None:
    """`up`, `finish` and a stack's `update` from an installed release upload its own files, so they refuse an
    install that a newer relay made. From a checkout the owner chose the commit. `ssm` is None
    for an install with no worker."""
    if not source.installed:
        return
    release_now = worker_release.read(ssm) if ssm is not None else None
    records = commits.recorded(connection, bucket, account, names)
    versions = commits.versions(connection, bucket, account)
    require_forward(source, env, known(records, names, release_now), head, allow_older, versions)

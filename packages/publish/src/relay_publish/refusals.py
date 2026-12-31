"""Pushes GitHub refuses in a way waiting cannot change, told in one plain sentence."""

import re
from collections.abc import Callable

from relay_domain.commandline import relay_command
from relay_domain.stacking import BRANCH_PREFIX

MAX_NAME = 100
OWNER_PUBLISH = f"{relay_command('publish')} RUN --as owner"

_WORKFLOW_TEXT = re.compile(
    r"refusing to allow an? (GitHub App|OAuth App|personal access token) to create or update "
    r"workflow `([^`\n]*)`"
)
_PERMISSION_DENIED = re.compile(r"Permission to \S+ denied to \S+")

_PLAIN: tuple[tuple[Callable[[str], bool], str], ...] = (
    (
        lambda text: (
            "GITHUB PUSH PROTECTION" in text
            or "Push cannot contain secrets" in text
            or "GH009" in text
        ),
        "GitHub's push protection found a secret in the run's commits, so it refused the push. "
        "If the secret is only a harmless sample, the owner can allow it on GitHub. Otherwise the "
        "work has to run again without it.",
    ),
    (
        lambda text: (
            ("GH006" in text and "Protected branch update failed" in text)
            or "protected branch hook declined" in text
        ),
        "The branch is protected, so GitHub refused the push. Check that the repository's branch "
        f"protection allows new branches that start with {BRANCH_PREFIX}.",
    ),
    (
        lambda text: "GH013" in text and "Repository rule violations found" in text,
        "A repository rule refused the push. Check which of the repository's rules apply to "
        f"branches that start with {BRANCH_PREFIX}.",
    ),
    (
        lambda text: (
            ("GH001" in text and "Large files detected" in text)
            or "exceeds GitHub's file size limit" in text
        ),
        "A file in the run's commits is over GitHub's 100 MB limit, so it refused the push. The "
        "work has to run again without that file.",
    ),
    (
        lambda text: (
            "Write access to repository not granted" in text
            or _PERMISSION_DENIED.search(text) is not None
        ),
        "GitHub says this credential has no write access to the repository, so it refused "
        "the push. The owner has to give it access.",
    ),
)


def _name(path: str) -> str:
    return path if len(path) <= MAX_NAME else path[: MAX_NAME - 3] + "..."


def workflow_refusal(path: str, credential: str) -> str:
    """The sentence for a push of a workflow file with a credential that may not change one."""
    what = f"changes {_name(path)}" if path else "changes a workflow file"
    if credential == "GitHub App":
        return (
            f"This run {what}, and the GitHub App can't push workflow files. Push it with your own "
            f"account (`{OWNER_PUBLISH}`) or give the App the workflows permission."
        )
    return (
        f"This run {what}, and the credential git used can't push workflow files. It needs the "
        "workflow scope."
    )


def refused_push(stderr: str) -> str | None:
    """The sentence for a push GitHub refused in a way waiting does not change, else None.

    The sentence repeats nothing git printed except a workflow file's path.
    """
    if match := _WORKFLOW_TEXT.search(stderr):
        return workflow_refusal(match.group(2), match.group(1))
    return next((words for found, words in _PLAIN if found(stderr)), None)

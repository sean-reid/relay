"""Pushes GitHub refuses in a way waiting cannot change, told in one plain sentence."""

import re
from collections.abc import Callable

from relay_domain.stacking import BRANCH_PREFIX

MAX_NAME = 100
OWNER_PUBLISH = "agentctl publish RUN --as owner"

_WORKFLOW_TEXT = re.compile(
    r"refusing to allow an? (?:GitHub App|OAuth App|personal access token) to create or update "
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
        "The branch is protected, so GitHub refused the push. The owner can let the App push "
        f"branches that start with {BRANCH_PREFIX}.",
    ),
    (
        lambda text: "GH013" in text and "Repository rule violations found" in text,
        "A repository rule refused the push. The owner can change the rule so that the App may push "
        f"branches that start with {BRANCH_PREFIX}.",
    ),
    (
        lambda text: (
            ("GH001" in text and "Large files detected" in text)
            or "exceeds GitHub's file size limit" in text
        ),
        "A file in the run's commits is over GitHub's 100 MB limit, so it refused the push.",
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


def workflow_refusal(path: str | None) -> str:
    """The sentence for a push of a workflow file by an App without the `workflows` permission."""
    what = f"changes {_name(path)}" if path else "changes a workflow file"
    return (
        f"This run {what}, and the GitHub App can't push workflow files. "
        f"Push it with your own account (`{OWNER_PUBLISH}`) or give the App the workflows permission."
    )


def refused_push(stderr: str) -> str | None:
    """The sentence for a push GitHub refused in a way waiting does not change, else None.

    The sentence repeats nothing git printed except a workflow file's path.
    """
    if match := _WORKFLOW_TEXT.search(stderr):
        return workflow_refusal(match.group(1) or None)
    return next((words for found, words in _PLAIN if found(stderr)), None)

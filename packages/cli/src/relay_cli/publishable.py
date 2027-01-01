"""Whether the cloud's token function would publish to a repository, asked of the API."""

from dataclasses import dataclass
from typing import Any

from relay_cli.auth import AuthError, LoginRequiredError
from relay_cli.remote import ApiClient, RemoteError

TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class Answer:
    """`allowed` is None when it cannot be told, or when `configured` is False and the install
    has no list to tell it by. `listed_as` is the list's spelling when it differs from the
    repository's in case alone, which the token function refuses."""

    allowed: bool | None
    listed_as: str | None = None
    configured: bool = True


UNKNOWN = Answer(None)
NO_LIST = Answer(None, configured=False)


def publishable(client: ApiClient | None, repository: str) -> Answer:
    """Whether `repository` is in relay's list. It is unknown with no client, an API that has no
    such route, or any failure to ask. Nothing is raised, since a submit goes on then."""
    if client is None:
        return UNKNOWN
    try:
        found: Any = client.json(
            "GET",
            "/repositories/publishing",
            params={"repository": repository},
            tries=1,
            timeout=TIMEOUT_SECONDS,
        )
    except (RemoteError, AuthError, LoginRequiredError, OSError):
        return UNKNOWN
    if not isinstance(found, dict):
        return UNKNOWN
    if found.get("configured") is False:
        return NO_LIST
    allowed = found.get("allowed")
    if not isinstance(allowed, bool):
        return UNKNOWN
    spelled = found.get("listed_as")
    return Answer(allowed, spelled if isinstance(spelled, str) else None)

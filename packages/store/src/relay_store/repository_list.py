"""The list of repositories relay may publish to, as the token function and the API read it."""

from typing import Any

from botocore.exceptions import ClientError
from pydantic import TypeAdapter, ValidationError

from relay_domain.identifiers import Repository

# Names the SSM parameter holding the list, for the token function and the API alike.
PARAMETER_VARIABLE = "RELAY_BROKER_REPOSITORIES_PARAMETER"
_REPOSITORY = TypeAdapter(Repository)


class RepositoriesUnreadableError(Exception):
    """The list of repositories could not be read."""


class RepositoryList:
    """The repositories tokens may be issued for, read from one SSM parameter on every call so
    an edit takes effect at once. The parameter is comma separated `owner/name` entries; blank
    entries are skipped, a malformed one is ignored and reported by its position, and a missing
    parameter lists nothing. A repository is listed only when it is spelled as an entry is."""

    def __init__(self, ssm: Any, parameter: str) -> None:
        self._ssm = ssm
        self._parameter = parameter

    def read(self) -> tuple[frozenset[str], tuple[int, ...]]:
        """The listed repositories and the positions of the entries that were ignored."""
        try:
            value = str(self._ssm.get_parameter(Name=self._parameter)["Parameter"]["Value"])
        except ClientError as error:
            if error.response["Error"]["Code"] == "ParameterNotFound":
                return frozenset(), ()
            raise RepositoriesUnreadableError(
                "the list of repositories could not be read"
            ) from None
        except Exception:
            raise RepositoriesUnreadableError(
                "the list of repositories could not be read"
            ) from None
        listed: set[str] = set()
        ignored: list[int] = []
        for position, raw in enumerate(value.split(",")):
            entry = raw.strip()
            if not entry:
                continue
            try:
                listed.add(_REPOSITORY.validate_python(entry))
            except ValidationError:
                ignored.append(position)
        return frozenset(listed), tuple(ignored)

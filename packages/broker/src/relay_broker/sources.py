"""What the function reads from outside the table: the kept manifest and the App's key."""

from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import ClientError
from pydantic import TypeAdapter, ValidationError

from relay_broker.decide import Manifest
from relay_domain.hashing import manifest_hash
from relay_domain.identifiers import Repository
from relay_domain.manifest import RunManifest

MAX_MANIFEST_BYTES = 1024 * 1024
MISSING = {"NoSuchKey", "404", "403", "AccessDenied"}


class KeyUnreadableError(Exception):
    """The App's key or id could not be read."""


class AppNotSetUpError(KeyUnreadableError):
    """Neither the App's id nor its key is in Parameter Store, so no App is set up."""


class HalfStoredError(KeyUnreadableError):
    """One of the App's id and key is in Parameter Store and the other is not."""


class RepositoriesUnreadableError(Exception):
    """The list of repositories could not be read."""


_REPOSITORY = TypeAdapter(Repository)


class RepositoryList:
    """The repositories tokens may be issued for, read from one SSM parameter on every call so
    an edit takes effect at once. The parameter is comma separated `owner/name` entries; blank
    entries are skipped, a malformed one is ignored and reported by its position, and a missing
    parameter lists nothing."""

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


def read_manifest(client: Any, bucket: str, revision: str) -> Manifest | None:
    """The manifest under `inputs/<revision>/`, or None when there is none or it is not one.

    Only that one object is read. The role cannot list the bucket, so S3 answers a missing key
    with 403, which counts as missing; any other error is raised.
    """
    try:
        response = client.get_object(Bucket=bucket, Key=f"inputs/{revision}/manifest.json")
    except ClientError as error:
        if error.response["Error"]["Code"] in MISSING:
            return None
        raise
    body = response["Body"].read(MAX_MANIFEST_BYTES + 1)
    if len(body) > MAX_MANIFEST_BYTES:
        return None
    try:
        manifest = RunManifest.model_validate_json(body)
    except ValueError:
        return None
    return Manifest(manifest_hash(manifest), manifest.source.repository)


@dataclass(frozen=True)
class Key:
    app_id: str
    pem: bytes = field(repr=False)


class KeySource:
    """The App's id and private key from SSM, read on first use and kept for the life of the
    execution environment. Neither is ever put in an environment variable, a log line, or an
    exception message."""

    def __init__(self, ssm: Any, key_parameter: str, id_parameter: str) -> None:
        self._ssm = ssm
        self._key_parameter = key_parameter
        self._id_parameter = id_parameter
        self._held: Key | None = None

    def __repr__(self) -> str:
        return "KeySource()"

    def get(self) -> Key:
        if self._held is None:
            self._held = self._pair()
        return self._held

    def refresh(self) -> bool:
        """Reads the pair again, for after GitHub refused the one held. True when it changed, so
        a replaced key is picked up without waiting for a new environment. A pair that is gone
        or half there raises; a read that fails keeps the held pair."""
        try:
            fresh = self._pair()
        except (AppNotSetUpError, HalfStoredError):
            raise
        except KeyUnreadableError:
            return False
        held = self._held
        if held is not None and (fresh.app_id, fresh.pem) == (held.app_id, held.pem):
            return False
        self._held = fresh
        return True

    def _pair(self) -> Key:
        found: dict[str, str] = {}
        for name in (self._id_parameter, self._key_parameter):
            try:
                found[name] = self._read(name)
            except ClientError as error:
                if error.response["Error"]["Code"] != "ParameterNotFound":
                    raise KeyUnreadableError("the App's key could not be read") from None
            except Exception:
                raise KeyUnreadableError("the App's key could not be read") from None
        if not found:
            raise AppNotSetUpError("no App is set up")
        if len(found) == 1:
            raise HalfStoredError("only part of the App's details is stored")
        app_id = found[self._id_parameter].strip()
        pem = found[self._key_parameter].encode()
        if not app_id or not pem.strip():
            raise KeyUnreadableError("the App's key could not be read")
        return Key(app_id, pem)

    def _read(self, name: str) -> str:
        reply = self._ssm.get_parameter(Name=name, WithDecryption=True)
        return str(reply["Parameter"]["Value"])

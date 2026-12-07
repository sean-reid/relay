"""Installation tokens, minted once and reused until they near their expiry."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from relay_publish.appconfig import (
    APP_ID_VARIABLE,
    JWT_LIFETIME_SECONDS,
    KEY_FILE_VARIABLE,
    AppConfig,
    app_jwt,
    read_key,
)
from relay_publish.pacing import Pacer
from relay_publish.publish import PublishError, RefusedError
from relay_publish.transport import Api, ApiError

PERMISSIONS = {"contents": "write", "pull_requests": "write"}
REFRESH_MARGIN_SECONDS = 300
JWT_REFRESH_MARGIN_SECONDS = 60
_Key = tuple[str, int, str, tuple[tuple[str, str], ...]]


@dataclass(frozen=True)
class _Minted:
    token: str = field(repr=False)
    expires_at: float


class CredentialsRejectedError(PublishError):
    """GitHub answered 401: it does not accept the App's id and key."""


class RepositoryUnavailableError(RefusedError):
    """The App is not installed on the repository, or the repository has moved."""


def _expiry(raw: object) -> float:
    """The API's `expires_at` as epoch seconds; a missing or odd one is already past."""
    try:
        stamp = datetime.fromisoformat(str(raw))
    except ValueError:
        return 0.0
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp()


class InstallationTokens:
    """The App's token for one repository, cached by app, installation, repository, permissions.

    Nothing is written to disk and no token appears in the repr.
    """

    def __init__(
        self,
        config: AppConfig,
        repository: str,
        sleep: Callable[[float], None] = time.sleep,
        *,
        wall: Callable[[], float] = time.time,
        pacer: Pacer | None = None,
        key: Callable[[], bytes] | None = None,
    ) -> None:
        self._config = config
        self._key = key or (lambda: read_key(config.key_file))
        self._repository = repository
        self._sleep = sleep
        self._wall = wall
        self._pacer = pacer or Pacer(sleep)
        self._lock = self._pacer.lock
        self._installation: int | None = None
        self._minted: dict[_Key, _Minted] = {}
        self._jwt: tuple[str, float] | None = None

    def __repr__(self) -> str:
        return f"InstallationTokens({self._repository!r})"

    def _cache_key(self, installation: int) -> _Key:
        permissions = tuple(sorted(PERMISSIONS.items()))
        return (self._config.app_id, installation, self._repository, permissions)

    def current(self) -> str:
        return self.issued()[0]

    def issued(self) -> tuple[str, float]:
        """The token to send now and the epoch second it expires."""
        with self._lock:
            if self._installation is not None:
                held = self._minted.get(self._cache_key(self._installation))
                if held and self._wall() < held.expires_at - REFRESH_MARGIN_SECONDS:
                    return held.token, held.expires_at
            minted = self._mint()
            return minted.token, minted.expires_at

    def reject(self, token: str) -> bool:
        with self._lock:
            stale = [key for key, held in self._minted.items() if held.token == token]
            for key in stale:
                del self._minted[key]
            if stale:
                self._installation = None
            return bool(stale)

    def _app_jwt(self) -> str:
        now = self._wall()
        if self._jwt is not None and now < self._jwt[1] - JWT_REFRESH_MARGIN_SECONDS:
            return self._jwt[0]
        signed = app_jwt(self._config.app_id, self._key(), now)
        self._jwt = (signed, int(now) + JWT_LIFETIME_SECONDS)
        return signed

    def _failure(
        self, error: ApiError, translate: Callable[[ApiError, str], PublishError]
    ) -> PublishError:
        if error.status == 401:
            self._jwt = None
            return CredentialsRejectedError(
                "GitHub rejected the App's credentials (401); check "
                f"{APP_ID_VARIABLE}, {KEY_FILE_VARIABLE} and this machine's clock"
            )
        return translate(error, self._repository)

    def _mint(self) -> _Minted:
        owner, _, name = self._repository.partition("/")
        if not owner or not name or "/" in name:
            raise PublishError(f"{self._repository} is not owner/name")
        api = Api(
            self._config.api, self._app_jwt(), self._sleep, wall=self._wall, pacer=self._pacer
        )
        try:
            try:
                found = api.send("GET", f"/repos/{owner}/{name}/installation")
            except ApiError as error:
                raise self._failure(error, _lookup_failure) from None
            installation = int(found.json()["id"])
            try:
                minted = api.send(
                    "POST",
                    f"/app/installations/{installation}/access_tokens",
                    {"repositories": [name], "permissions": PERMISSIONS},
                )
            except ApiError as error:
                raise self._failure(error, _mint_failure) from None
            reply = minted.json()
            held = _Minted(str(reply["token"]), _expiry(reply.get("expires_at")))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise PublishError("GitHub's installation reply was not what was expected") from None
        finally:
            api.close()
        self._installation = installation
        self._minted[self._cache_key(installation)] = held
        return held


def _lookup_failure(error: ApiError, repository: str) -> PublishError:
    if error.status == 404:
        return RepositoryUnavailableError(
            f"the GitHub App is not installed on {repository}; install it there or pass --as owner"
        )
    if 300 <= error.status < 400:
        return RepositoryUnavailableError(
            f"{repository} has moved or been renamed (GitHub answered {error.status}); "
            "correct the repository in the manifest"
        )
    return error


def _mint_failure(error: ApiError, repository: str) -> PublishError:
    if error.status in (403, 422) and not error.rate_limited:
        return PublishError(
            f"the GitHub App lacks Contents or Pull requests write on {repository} "
            f"(GitHub answered {error.status}); grant both and accept them on the installation"
        )
    if 300 <= error.status < 400:
        return RepositoryUnavailableError(
            f"{repository} has moved or been renamed (GitHub answered {error.status}); "
            "correct the repository in the manifest"
        )
    return error

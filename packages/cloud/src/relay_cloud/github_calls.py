"""The calls to GitHub: the one exchange of the code, and questions asked as the App."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx2

from relay_cloud.errors import CloudError
from relay_cloud.github_host import GitHubHost
from relay_cloud.quiet import unlogged
from relay_publish.appconfig import app_jwt
from relay_publish.publish import PublishError
from relay_publish.transport import Api, ApiError

EXCHANGE_SECONDS = 30.0
PAGES = 10
PAGE_SIZE = 100
CLOCK_SLACK_SECONDS = 60.0


class KeyRejectedError(CloudError):
    """GitHub answered 401: it does not accept the App's id and key."""


class UnavailableError(CloudError):
    """GitHub could not give an answer, so nothing is known about the key."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class KeyUnusableError(CloudError):
    """The key is not an unencrypted RSA private key, so GitHub was never asked."""


class MaybeMadeError(CloudError):
    """The exchange failed in the end, and the owner has already clicked Create on GitHub, so
    the App may exist."""


@dataclass(frozen=True)
class AppKey:
    app_id: str
    pem: bytes = field(repr=False)


@dataclass(frozen=True)
class Created:
    key: AppKey
    name: str
    slug: str
    owner: str


@dataclass(frozen=True)
class AppInfo:
    app_id: str
    name: str
    slug: str
    owner: str = ""
    owner_type: str = ""


@dataclass(frozen=True)
class Installation:
    installation_id: int
    account: str
    suspended: bool
    permissions: dict[str, str]
    selection: str
    address: str


def exchange(
    host: GitHubHost,
    code: str,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = 4,
    pause: float = 1.5,
) -> Created:
    """Turns the code into the App. Only its id, key, name, slug and owner are read out of the
    reply; the client secret and the webhook secret are never kept. A connection that could not be
    made is tried again with the same code, which it did not use. Anything else that goes wrong
    after the request was sent is not repeated."""
    response = None
    for attempt in range(attempts):
        try:
            with (
                unlogged(),
                httpx2.Client(
                    timeout=EXCHANGE_SECONDS,
                    headers={"Accept": "application/vnd.github+json", "User-Agent": "relay"},
                ) as client,
            ):
                response = client.post(
                    f"{host.api}/app-manifests/{quote(code, safe='')}/conversions"
                )
            break
        except (httpx2.ConnectError, httpx2.ConnectTimeout):
            if attempt + 1 == attempts:
                raise MaybeMadeError("I couldn't reach GitHub") from None
            sleep(pause)
        except httpx2.HTTPError as error:
            raise MaybeMadeError(f"GitHub did not answer ({type(error).__name__})") from None
    assert response is not None
    if response.status_code != 201:
        raise MaybeMadeError(f"GitHub answered {response.status_code}")
    try:
        reply = response.json()
        owner = reply["owner"]
        return Created(
            AppKey(str(reply["id"]), str(reply["pem"]).encode()),
            str(reply["name"]),
            str(reply["slug"]),
            str(owner["login"]) if isinstance(owner, dict) else "",
        )
    except (ValueError, KeyError, TypeError):
        raise MaybeMadeError("GitHub's answer could not be read") from None


def clock_offset(host: GitHubHost, wall: Callable[[], float] = time.time) -> float | None:
    """Seconds this computer's clock is ahead of GitHub's, from the Date header of any answer,
    or None when GitHub gives none."""
    try:
        with httpx2.Client(timeout=10.0, headers={"User-Agent": "relay"}) as client:
            stamp = client.get(host.api).headers.get("Date")
        return None if stamp is None else wall() - parsedate_to_datetime(stamp).timestamp()
    except (httpx2.HTTPError, ValueError, TypeError):
        return None


def skewed(offset: float | None) -> bool:
    return offset is not None and abs(offset) > CLOCK_SLACK_SECONDS


class AsApp:
    """Questions asked as the App, proving who it is with a token signed by its key."""

    def __init__(
        self,
        host: GitHubHost,
        key: AppKey,
        sleep: Callable[[float], None] = time.sleep,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._host = host
        self._key = key
        self._sleep = sleep
        self._wall = wall

    def __repr__(self) -> str:
        return f"AsApp({self._key.app_id!r})"

    def _jwt(self) -> str:
        try:
            return app_jwt(self._key.app_id, self._key.pem, self._wall())
        except PublishError:
            raise KeyUnusableError("The key is not a private key I can use.") from None

    def _get(self, path: str, bearer: str | None = None, **params: str) -> Any:
        api = Api(self._host.api, bearer or self._jwt(), self._sleep, wall=self._wall)
        try:
            return api.send("GET", path, params=params or None).json()
        except ApiError as error:
            raise self._failed(error) from None
        except ValueError:
            raise UnavailableError("GitHub's answer was not what I expected.") from None
        finally:
            api.close()

    def _failed(self, error: ApiError) -> CloudError:
        if error.status == 401:
            return KeyRejectedError("GitHub does not accept the App's key.")
        if error.unreachable:
            return UnavailableError("I couldn't reach GitHub.")
        return UnavailableError(f"GitHub answered {error.status}.", error.status)

    def info(self) -> AppInfo:
        try:
            reply = self._get("/app")
            owner = reply.get("owner") or {}
            found = AppInfo(
                str(reply["id"]),
                str(reply["name"]),
                str(reply["slug"]),
                str(owner.get("login") or ""),
                str(owner.get("type") or ""),
            )
        except (KeyError, TypeError):
            raise UnavailableError(
                "GitHub's answer about the App was not what I expected."
            ) from None
        if found.app_id != self._key.app_id:
            raise KeyRejectedError("That key belongs to a different App than that id.")
        return found

    def installations(self) -> list[Installation]:
        found: list[Installation] = []
        try:
            for page in range(1, PAGES + 1):
                reply = self._get("/app/installations", per_page=str(PAGE_SIZE), page=str(page))
                found.extend(self._installation(item) for item in reply)
                if len(reply) < PAGE_SIZE:
                    break
        except (KeyError, TypeError, ValueError):
            raise UnavailableError("GitHub's list of installations was not as expected.") from None
        return found

    def _installation(self, item: dict[str, Any]) -> Installation:
        account = str(item["account"]["login"])
        kind = str(item["account"].get("type", "User"))
        number = int(item["id"])
        web = self._host.web
        fallback = (
            f"{web}/organizations/{account}/settings/installations/{number}"
            if kind == "Organization"
            else f"{web}/settings/installations/{number}"
        )
        return Installation(
            number,
            account,
            item.get("suspended_at") is not None,
            {str(k): str(v) for k, v in dict(item.get("permissions") or {}).items()},
            str(item.get("repository_selection", "selected")),
            str(item.get("html_url") or fallback),
        )

    def repositories(self, installation_id: int) -> tuple[list[str], bool]:
        """The repositories the installation can reach, read with a token for that installation,
        and whether the list was cut at the limit. The token is revoked afterwards."""
        api = Api(self._host.api, self._jwt(), self._sleep, wall=self._wall)
        try:
            token = str(
                api.send("POST", f"/app/installations/{installation_id}/access_tokens").json()[
                    "token"
                ]
            )
        except ApiError as error:
            raise self._failed(error) from None
        except (ValueError, KeyError, TypeError):
            raise UnavailableError("GitHub's installation token was not as expected.") from None
        finally:
            api.close()
        names: list[str] = []
        total = 0
        try:
            for page in range(1, PAGES + 1):
                reply = self._get(
                    "/installation/repositories", token, per_page=str(PAGE_SIZE), page=str(page)
                )
                batch = [str(item["full_name"]) for item in reply["repositories"]]
                names.extend(batch)
                total = int(reply.get("total_count", len(names)))
                if len(batch) < PAGE_SIZE:
                    break
        except KeyRejectedError:
            raise UnavailableError(
                "GitHub would not list the installation's repositories."
            ) from None
        except (KeyError, TypeError):
            raise UnavailableError("GitHub's list of repositories was not as expected.") from None
        finally:
            self._revoke(token)
        return names, total > len(names)

    def _revoke(self, token: str) -> None:
        api = Api(self._host.api, token, self._sleep, wall=self._wall)
        try:
            api.send("DELETE", "/installation/token")
        except Exception:
            pass
        finally:
            api.close()

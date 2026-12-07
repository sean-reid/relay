"""The calls to GitHub: the one exchange of the code, and questions asked as the App."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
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


class KeyRejectedError(CloudError):
    """GitHub does not accept the App's id and key."""


class CodeRefusedError(CloudError):
    """GitHub would not turn the code into an App."""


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


@dataclass(frozen=True)
class Installation:
    installation_id: int
    account: str
    suspended: bool


def exchange(host: GitHubHost, code: str) -> Created:
    """Turns the code into the App. Only its id, key, name, slug and owner are read out of the
    reply; the client secret and the webhook secret are never kept."""
    try:
        with (
            unlogged(),
            httpx2.Client(
                timeout=EXCHANGE_SECONDS,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "relay"},
            ) as client,
        ):
            response = client.post(f"{host.api}/app-manifests/{quote(code, safe='')}/conversions")
    except httpx2.HTTPError as error:
        raise CloudError(
            f"I couldn't reach GitHub to finish making the App ({type(error).__name__})."
        ) from None
    if response.status_code in (404, 422):
        raise CodeRefusedError(
            "GitHub would not finish making the App: the code was used already or has "
            "expired. If the App was made, delete it in your GitHub settings. Then run me again."
        )
    if response.status_code != 201:
        raise CloudError(f"GitHub answered {response.status_code} when I asked it for the App.")
    try:
        reply = response.json()
        owner = reply["owner"]
        created = Created(
            AppKey(str(reply["id"]), str(reply["pem"]).encode()),
            str(reply["name"]),
            str(reply["slug"]),
            str(owner["login"]) if isinstance(owner, dict) else "",
        )
    except (ValueError, KeyError, TypeError):
        raise CloudError("GitHub's answer was not what I expected. I stored nothing.") from None
    return created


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

    def _get(self, path: str, bearer: str | None = None, **params: str) -> Any:
        try:
            token = bearer or app_jwt(self._key.app_id, self._key.pem, self._wall())
        except PublishError:
            raise KeyRejectedError("The key is not a private key I can use.") from None
        api = Api(self._host.api, token, self._sleep, wall=self._wall)
        try:
            return api.send("GET", path, params=params or None).json()
        except ApiError as error:
            raise self._failed(error) from None
        except ValueError:
            raise CloudError("GitHub's answer was not what I expected.") from None
        finally:
            api.close()

    def _failed(self, error: ApiError) -> CloudError:
        if error.status == 401:
            return KeyRejectedError(
                "GitHub does not accept the App's key. If the key is right, check this "
                "computer's clock."
            )
        if error.unreachable:
            return CloudError("I couldn't reach GitHub. Check the connection and run me again.")
        return CloudError(f"GitHub answered {error.status} when I asked about the App.")

    def info(self) -> AppInfo:
        try:
            reply = self._get("/app")
            found = AppInfo(str(reply["id"]), str(reply["name"]), str(reply["slug"]))
        except (KeyError, TypeError):
            raise CloudError("GitHub's answer about the App was not what I expected.") from None
        if found.app_id != self._key.app_id:
            raise KeyRejectedError("That key belongs to a different App than that id.")
        return found

    def installations(self) -> list[Installation]:
        try:
            reply = self._get("/app/installations", per_page="100")
            return [
                Installation(
                    int(item["id"]),
                    str(item["account"]["login"]),
                    item.get("suspended_at") is not None,
                )
                for item in reply
            ]
        except (KeyError, TypeError, ValueError):
            raise CloudError("GitHub's list of installations was not what I expected.") from None

    def repositories(self, installation_id: int) -> list[str]:
        """The repositories the installation can reach, read with a token for that installation."""
        api = Api(
            self._host.api,
            app_jwt(self._key.app_id, self._key.pem, self._wall()),
            self._sleep,
            wall=self._wall,
        )
        try:
            token = str(
                api.send("POST", f"/app/installations/{installation_id}/access_tokens").json()[
                    "token"
                ]
            )
        except ApiError as error:
            raise self._failed(error) from None
        except (ValueError, KeyError, TypeError):
            raise CloudError("GitHub's installation token was not what I expected.") from None
        finally:
            api.close()
        names: list[str] = []
        try:
            for page in range(1, PAGES + 1):
                reply = self._get(
                    "/installation/repositories", token, per_page="100", page=str(page)
                )
                batch = [str(item["full_name"]) for item in reply["repositories"]]
                names.extend(batch)
                if len(batch) < 100:
                    break
        except KeyRejectedError:
            raise CloudError("GitHub would not list the installation's repositories.") from None
        except (KeyError, TypeError):
            raise CloudError("GitHub's list of repositories was not what I expected.") from None
        return names

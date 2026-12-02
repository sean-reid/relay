"""Publish as a GitHub App: a short-lived installation token narrowed to one repository."""

import time
from collections.abc import Callable

from relay_publish.appconfig import (
    API_VARIABLE,
    APP_ID_VARIABLE,
    DEFAULT_API,
    KEY_FILE_VARIABLE,
    AppConfig,
    app_jwt,
    configuration,
    read_key,
)
from relay_publish.brokered import BrokeredTokens, Invoke, lambda_invoker
from relay_publish.conditional import ConditionalCache
from relay_publish.pacing import Pacer
from relay_publish.publish import Found, PublishError, PullRequests, ranked
from relay_publish.stack_pulls import (
    Bodies,
    rest_comment,
    rest_edit_body,
    rest_open,
    rest_opened,
    rest_opened_url,
    rest_pull,
)
from relay_publish.tokens import PERMISSIONS, InstallationTokens
from relay_publish.transport import (
    MAX_RETRY_AFTER_SECONDS,
    TIMEOUT_SECONDS,
    Api,
    ApiError,
    TokenSource,
)

__all__ = [
    "API_VARIABLE",
    "APP_ID_VARIABLE",
    "DEFAULT_API",
    "KEY_FILE_VARIABLE",
    "MAX_RETRY_AFTER_SECONDS",
    "PERMISSIONS",
    "TIMEOUT_SECONDS",
    "Api",
    "ApiError",
    "AppConfig",
    "AppSession",
    "GitHubApp",
    "app_jwt",
    "configuration",
    "installation_token",
    "read_key",
]

MAX_PAGES = 50


def installation_token(config: AppConfig, repository: str) -> str:
    """A token for `repository` alone, with only the permissions publishing needs."""
    return InstallationTokens(config, repository).current()


class GitHubApp:
    """Pull requests over the REST API with an installation token."""

    def __init__(
        self,
        token: str | TokenSource,
        api: str = DEFAULT_API,
        sleep: Callable[[float], None] = time.sleep,
        *,
        wall: Callable[[], float] = time.time,
        pacer: Pacer | None = None,
        cache: ConditionalCache | None = None,
    ) -> None:
        self._api = Api(api, token, sleep, wall=wall, pacer=pacer, cache=cache)
        self._bodies = Bodies()

    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
        owner = repository.partition("/")[0]
        path = f"/repos/{repository}/pulls"
        params: dict[str, str] | None = {
            "head": f"{owner}:{head}",
            "base": base,
            "state": "all",
            "per_page": "100",
        }
        found: list[Found] = []
        for _ in range(MAX_PAGES):
            response = self._api.send("GET", path, params=params)
            try:
                found.extend(
                    self._bodies.note(repository, rest_pull(item)) for item in response.json()
                )
            except (ValueError, KeyError, TypeError):
                raise PublishError("GitHub's pull request list was not what was expected") from None
            following = response.links.get("next", {}).get("url")
            if following is None:
                return ranked(found)
            path, params = following, None
        raise PublishError(f"GitHub listed more than {MAX_PAGES} pages of pull requests")

    def pull(self, repository: str, number: int) -> Found:
        """The current state of one pull request."""
        response = self._api.send("GET", f"/repos/{repository}/pulls/{number}")
        try:
            return self._bodies.note(repository, rest_pull(response.json()))
        except (ValueError, KeyError, TypeError):
            raise PublishError("GitHub's pull request was not what was expected") from None

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        return rest_opened_url(rest_open(self._api, repository, head, base, title, body))

    def open_pull(self, repository: str, head: str, base: str, title: str, body: str) -> Found:
        opened = rest_opened(rest_open(self._api, repository, head, base, title, body))
        return self._bodies.note(repository, opened)

    def edit_body(self, repository: str, number: int, body: str) -> bool:
        if self._bodies.same(repository, number, body):
            return False
        rest_edit_body(self._api, repository, number, body)
        self._bodies.set(repository, number, body)
        return True

    def comment(self, repository: str, number: int, body: str) -> str:
        return rest_comment(self._api, repository, number, body)

    def close(self) -> None:
        self._api.close()


class AppSession(PullRequests):
    """The App for one repository. The token is minted the first time something needs it.

    With a token function in the configuration the token comes from it, for `run_id`; `invoke`
    replaces the call to it.
    """

    def __init__(
        self,
        repository: str,
        config: AppConfig,
        sleep: Callable[[float], None] = time.sleep,
        *,
        wall: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        run_id: str | None = None,
        invoke: Invoke | None = None,
    ) -> None:
        self._repository = repository
        self._config = config
        self._sleep = sleep
        self._wall = wall
        self._pacer = Pacer(sleep, monotonic)
        self._cache = ConditionalCache()
        self._tokens: TokenSource
        if config.function is None:
            self._tokens = InstallationTokens(
                config, repository, sleep, wall=wall, pacer=self._pacer
            )
        elif run_id is None:
            raise PublishError("publishing through the token function needs the run's id")
        else:
            self._tokens = BrokeredTokens(
                run_id, repository, invoke or lambda_invoker(config.function), wall=wall
            )
        self._client: GitHubApp | None = None

    def __repr__(self) -> str:
        return f"AppSession({self._repository!r})"

    def token(self) -> str:
        return self._tokens.current()

    def _pulls(self) -> GitHubApp:
        if self._client is None:
            self._client = GitHubApp(
                self._tokens,
                self._config.api,
                self._sleep,
                wall=self._wall,
                pacer=self._pacer,
                cache=self._cache,
            )
        return self._client

    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
        return self._pulls().find(repository, head, base)

    def pull(self, repository: str, number: int) -> Found:
        return self._pulls().pull(repository, number)

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        return self._pulls().open(repository, head, base, title, body)

    def open_pull(self, repository: str, head: str, base: str, title: str, body: str) -> Found:
        return self._pulls().open_pull(repository, head, base, title, body)

    def edit_body(self, repository: str, number: int, body: str) -> bool:
        return self._pulls().edit_body(repository, number, body)

    def comment(self, repository: str, number: int, body: str) -> str:
        return self._pulls().comment(repository, number, body)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

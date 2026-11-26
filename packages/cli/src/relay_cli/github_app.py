"""Publish as a GitHub App: a short-lived installation token narrowed to one repository."""

import base64
import json
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from relay_cli.publish import Found, PublishError, PullState, ranked

APP_ID_VARIABLE = "RELAY_GITHUB_APP_ID"
KEY_FILE_VARIABLE = "RELAY_GITHUB_APP_KEY_FILE"
API_VARIABLE = "RELAY_GITHUB_API"
DEFAULT_API = "https://api.github.com"
PERMISSIONS = {"contents": "write", "pull_requests": "write"}
TIMEOUT_SECONDS = 20.0
MAX_RETRY_AFTER_SECONDS = 60.0
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "relay",
}


class ApiError(PublishError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class AppConfig:
    app_id: str
    key_file: Path
    api: str = DEFAULT_API


def configuration(env: Mapping[str, str] | None = None) -> AppConfig:
    """The App's settings from the environment, or a refusal that says what to set."""
    env = os.environ if env is None else env
    app_id = env.get(APP_ID_VARIABLE, "").strip()
    key_file = env.get(KEY_FILE_VARIABLE, "").strip()
    if not app_id or not key_file:
        raise PublishError(
            f"publishing as the GitHub App needs {APP_ID_VARIABLE} and {KEY_FILE_VARIABLE}; "
            "set both, or pass --as owner to use your own SSH key and GitHub CLI login"
        )
    api = env.get(API_VARIABLE, "").strip() or DEFAULT_API
    return AppConfig(app_id, Path(key_file).expanduser(), api.rstrip("/"))


def read_key(path: Path) -> bytes:
    """The key file's bytes, refused unless it is a regular file only its owner can use."""
    try:
        info = path.lstat()
    except OSError:
        raise PublishError(
            f"{path} does not exist; set {KEY_FILE_VARIABLE} to the App's private key file"
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise PublishError(f"{path} is a symlink; point {KEY_FILE_VARIABLE} at the key file itself")
    if not stat.S_ISREG(info.st_mode):
        raise PublishError(f"{path} is not a regular file")
    if info.st_mode & 0o177:
        raise PublishError(
            f"{path} has mode {stat.S_IMODE(info.st_mode):04o}; run: chmod 600 {path}"
        )
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            return handle.read()
    except OSError as error:
        raise PublishError(f"{path} cannot be read: {error.strerror}") from None


def _segment(value: Mapping[str, Any]) -> bytes:
    raw = json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def app_jwt(app_id: str, pem: bytes, now: float | None = None) -> str:
    """An RS256 token that proves the App's identity for nine minutes."""
    try:
        key = load_pem_private_key(pem, password=None)
    except (ValueError, TypeError):
        raise PublishError(
            f"{KEY_FILE_VARIABLE} does not hold an unencrypted PEM private key"
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise PublishError(f"{KEY_FILE_VARIABLE} does not hold an RSA private key")
    issued = int(time.time() if now is None else now)
    claims = {
        "iat": issued - JWT_BACKDATE_SECONDS,
        "exp": issued + JWT_LIFETIME_SECONDS,
        "iss": app_id,
    }
    signing = _segment({"alg": "RS256", "typ": "JWT"}) + b"." + _segment(claims)
    signature = key.sign(signing, padding.PKCS1v15(), hashes.SHA256())
    return (signing + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def _wait_for(response: httpx2.Response) -> float | None:
    """Seconds GitHub asks us to wait after a rate limit, if it asks and the wait is short."""
    if response.status_code not in (403, 429):
        return None
    raw = response.headers.get("Retry-After", "").strip()
    if not raw.isdigit() or len(raw) > 6 or float(raw) > MAX_RETRY_AFTER_SECONDS:
        return None
    return float(raw)


class Api:
    """The REST calls relay makes: a timeout on each, one retry after a rate limit."""

    def __init__(self, base: str, token: str, sleep: Callable[[float], None] = time.sleep) -> None:
        self._base = base.rstrip("/")
        self._token = token
        self._sleep = sleep
        self._client = httpx2.Client(timeout=TIMEOUT_SECONDS, headers=_HEADERS)

    def send(
        self, method: str, path: str, body: Mapping[str, Any] | None = None
    ) -> httpx2.Response:
        url = path if path.startswith("http") else f"{self._base}{path}"
        if not url.startswith(f"{self._base}/"):
            raise PublishError("GitHub pointed at an address outside its API; nothing was sent")
        response = self._request(method, url, body)
        wait = _wait_for(response)
        if wait is not None:
            self._sleep(wait)
            response = self._request(method, url, body)
        if response.status_code >= 400:
            raise self._refusal(method, url, response)
        return response

    def _request(self, method: str, url: str, body: Mapping[str, Any] | None) -> httpx2.Response:
        try:
            return self._client.request(
                method, url, json=body, headers={"Authorization": f"Bearer {self._token}"}
            )
        except httpx2.HTTPError as error:
            raise PublishError(f"GitHub could not be reached: {type(error).__name__}") from None

    def _refusal(self, method: str, url: str, response: httpx2.Response) -> ApiError:
        try:
            payload = response.json()
            message = str(payload["message"]) if isinstance(payload, dict) else ""
        except (ValueError, KeyError):
            message = ""
        message = message.replace(self._token, "[redacted]")
        route = url.removeprefix(self._base).partition("?")[0]
        text = f"GitHub refused {method} {route} with {response.status_code}: {message}"
        return ApiError(text.rstrip(": "), response.status_code)

    def close(self) -> None:
        self._client.close()


def installation_token(config: AppConfig, repository: str) -> str:
    """A token for `repository` alone, with only the permissions publishing needs."""
    owner, _, name = repository.partition("/")
    if not owner or not name or "/" in name:
        raise PublishError(f"{repository} is not owner/name")
    api = Api(config.api, app_jwt(config.app_id, read_key(config.key_file)))
    try:
        try:
            found = api.send("GET", f"/repos/{owner}/{name}/installation")
        except ApiError as error:
            if error.status == 404:
                raise PublishError(
                    f"the GitHub App is not installed on {repository}; install it there "
                    "or pass --as owner"
                ) from None
            raise
        minted = api.send(
            "POST",
            f"/app/installations/{found.json()['id']}/access_tokens",
            {"repositories": [name], "permissions": PERMISSIONS},
        )
        return str(minted.json()["token"])
    except (ValueError, KeyError, TypeError):
        raise PublishError("GitHub's installation reply was not what was expected") from None
    finally:
        api.close()


class GitHubApp:
    """Pull requests over the REST API with an installation token."""

    def __init__(
        self, token: str, api: str = DEFAULT_API, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._api = Api(api, token, sleep)

    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
        owner = repository.partition("/")[0]
        query = f"head={owner}:{head}&base={base}&state=all&per_page=100"
        path: str | None = f"/repos/{repository}/pulls?{query}"
        found: list[Found] = []
        while path is not None:
            response = self._api.send("GET", path)
            try:
                found.extend(_found(item) for item in response.json())
            except (ValueError, KeyError, TypeError):
                raise PublishError("GitHub's pull request list was not what was expected") from None
            path = response.links.get("next", {}).get("url")
        return ranked(found)

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        response = self._api.send(
            "POST",
            f"/repos/{repository}/pulls",
            {"title": title, "head": head, "base": base, "body": body},
        )
        try:
            return str(response.json()["html_url"])
        except (ValueError, KeyError, TypeError):
            raise PublishError("GitHub did not return the new pull request's URL") from None

    def close(self) -> None:
        self._api.close()


def _found(item: Mapping[str, Any]) -> Found:
    if item["merged_at"]:
        state = PullState.MERGED
    else:
        state = PullState.OPEN if item["state"] == "open" else PullState.CLOSED
    return Found(str(item["html_url"]), state, str(item["head"]["sha"]))


def sign_in(repository: str, env: Mapping[str, str] | None = None) -> tuple[str, GitHubApp]:
    """A token for `repository` and the pull request client that uses it."""
    config = configuration(env)
    token = installation_token(config, repository)
    return token, GitHubApp(token, config.api)

"""Publish as a GitHub App: a short-lived installation token narrowed to one repository."""

import base64
import errno
import json
import math
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from relay_publish.publish import Found, PublishError, PullRequests, PullState, ranked

APP_ID_VARIABLE = "RELAY_GITHUB_APP_ID"
KEY_FILE_VARIABLE = "RELAY_GITHUB_APP_KEY_FILE"
API_VARIABLE = "RELAY_GITHUB_API"
DEFAULT_API = "https://api.github.com"
PERMISSIONS = {"contents": "write", "pull_requests": "write"}
TIMEOUT_SECONDS = 20.0
MAX_RETRY_AFTER_SECONDS = 60.0
MAX_PAGES = 50
MAX_KEY_BYTES = 64 * 1024
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "relay",
}


class ApiError(PublishError):
    def __init__(self, message: str, status: int, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.rate_limited = rate_limited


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
    api = (env.get(API_VARIABLE, "").strip() or DEFAULT_API).rstrip("/")
    try:
        parts = urlsplit(api)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid:
        raise PublishError(f"{API_VARIABLE} is not an http or https URL")
    return AppConfig(app_id, Path(key_file).expanduser(), api)


def read_key(path: Path) -> bytes:
    """The key file's bytes. Every check runs on the one descriptor that is then read."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        raise PublishError(
            f"{path} does not exist; set {KEY_FILE_VARIABLE} to the App's private key file"
        ) from None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise PublishError(
                f"{path} is a symlink; point {KEY_FILE_VARIABLE} at the key file itself"
            ) from None
        raise PublishError(f"{path} cannot be opened: {error.strerror}") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise PublishError(f"{path} is not a regular file")
        if info.st_uid != os.geteuid():
            raise PublishError(f"{path} is owned by another user; chown it to yourself")
        if info.st_mode & 0o177:
            raise PublishError(
                f"{path} has mode {stat.S_IMODE(info.st_mode):04o}; run: chmod 600 {path}"
            )
        if info.st_size > MAX_KEY_BYTES:
            raise PublishError(f"{path} is larger than {MAX_KEY_BYTES} bytes, so it is not a key")
        data = os.read(descriptor, MAX_KEY_BYTES + 1)
    except OSError as error:
        raise PublishError(f"{path} cannot be read: {error.strerror}") from None
    finally:
        os.close(descriptor)
    if len(data) > MAX_KEY_BYTES:
        raise PublishError(f"{path} is larger than {MAX_KEY_BYTES} bytes, so it is not a key")
    return data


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


def _message(response: httpx2.Response) -> str:
    try:
        payload = response.json()
        return str(payload["message"]) if isinstance(payload, dict) else ""
    except (ValueError, KeyError):
        return ""


def _rate_limited(response: httpx2.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    return (
        response.headers.get("X-RateLimit-Remaining") == "0"
        or "rate limit" in _message(response).lower()
    )


def _seconds(raw: str) -> int | None:
    """A header value of ASCII digits, at most ten of them; anything else is no hint."""
    raw = raw.strip()
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 10 else None


def _wait_for(response: httpx2.Response) -> float | None:
    """Seconds to wait before the one retry, only after a rate limit and only if it is short."""
    if not _rate_limited(response):
        return None
    headers = response.headers
    wait = _seconds(headers.get("Retry-After", ""))
    if wait is None:
        reset = _seconds(headers.get("X-RateLimit-Reset", ""))
        if reset is None:
            return None
        wait = max(math.ceil(reset - time.time()), 0)
    return float(wait) if wait <= MAX_RETRY_AFTER_SECONDS else None


class Api:
    """The REST calls relay makes: a timeout on each, one retry after a rate limit."""

    def __init__(self, base: str, token: str, sleep: Callable[[float], None] = time.sleep) -> None:
        self._base = base.rstrip("/")
        self._token = token
        self._sleep = sleep
        self._client = httpx2.Client(timeout=TIMEOUT_SECONDS, headers=_HEADERS)

    def send(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> httpx2.Response:
        url = path if path.startswith("http") else f"{self._base}{path}"
        if not url.startswith(f"{self._base}/"):
            raise PublishError("GitHub pointed at an address outside its API; nothing was sent")
        response = self._request(method, url, body, params)
        wait = _wait_for(response)
        if wait is not None:
            self._sleep(wait)
            response = self._request(method, url, body, params)
        if response.status_code >= 300:
            raise self._refusal(method, url, response)
        return response

    def _request(
        self,
        method: str,
        url: str,
        body: Mapping[str, Any] | None,
        params: Mapping[str, str] | None,
    ) -> httpx2.Response:
        try:
            return self._client.request(
                method,
                url,
                json=body,
                params=params,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as error:
            raise PublishError(f"GitHub could not be reached ({type(error).__name__})") from None

    def _refusal(self, method: str, url: str, response: httpx2.Response) -> ApiError:
        message = _message(response).replace(self._token, "[redacted]")
        route = url.removeprefix(self._base).partition("?")[0]
        text = f"GitHub refused {method} {route} with {response.status_code}: {message}"
        return ApiError(text.rstrip(": "), response.status_code, _rate_limited(response))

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
            raise _lookup_failure(error, repository) from None
        try:
            minted = api.send(
                "POST",
                f"/app/installations/{found.json()['id']}/access_tokens",
                {"repositories": [name], "permissions": PERMISSIONS},
            )
        except ApiError as error:
            raise _mint_failure(error, repository) from None
        return str(minted.json()["token"])
    except (ValueError, KeyError, TypeError):
        raise PublishError("GitHub's installation reply was not what was expected") from None
    finally:
        api.close()


def _lookup_failure(error: ApiError, repository: str) -> PublishError:
    if error.status == 404:
        return PublishError(
            f"the GitHub App is not installed on {repository}; install it there or pass --as owner"
        )
    if 300 <= error.status < 400:
        return PublishError(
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
        return PublishError(
            f"{repository} has moved or been renamed (GitHub answered {error.status}); "
            "correct the repository in the manifest"
        )
    return error


class GitHubApp:
    """Pull requests over the REST API with an installation token."""

    def __init__(
        self, token: str, api: str = DEFAULT_API, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._api = Api(api, token, sleep)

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
                found.extend(_found(item) for item in response.json())
            except (ValueError, KeyError, TypeError):
                raise PublishError("GitHub's pull request list was not what was expected") from None
            following = response.links.get("next", {}).get("url")
            if following is None:
                return ranked(found)
            path, params = following, None
        raise PublishError(f"GitHub listed more than {MAX_PAGES} pages of pull requests")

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


class AppSession(PullRequests):
    """The App for one repository. The token is minted the first time something needs it."""

    def __init__(self, repository: str, config: AppConfig) -> None:
        self._repository = repository
        self._config = config
        self._token: str | None = None
        self._client: GitHubApp | None = None

    def token(self) -> str:
        if self._token is None:
            self._token = installation_token(self._config, self._repository)
        return self._token

    def _pulls(self) -> GitHubApp:
        if self._client is None:
            self._client = GitHubApp(self.token(), self._config.api)
        return self._client

    def find(self, repository: str, head: str, base: str) -> tuple[Found, ...]:
        return self._pulls().find(repository, head, base)

    def open(self, repository: str, head: str, base: str, title: str, body: str) -> str:
        return self._pulls().open(repository, head, base, title, body)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

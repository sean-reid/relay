"""The GitHub App's settings and the credentials that prove its identity."""

import base64
import errno
import json
import os
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from relay_publish.publish import PublishError

APP_ID_VARIABLE = "RELAY_GITHUB_APP_ID"
KEY_FILE_VARIABLE = "RELAY_GITHUB_APP_KEY_FILE"
FUNCTION_VARIABLE = "RELAY_GITHUB_TOKEN_FUNCTION"
API_VARIABLE = "RELAY_GITHUB_API"
DEFAULT_API = "https://api.github.com"
MAX_KEY_BYTES = 64 * 1024
NO_KEY = Path()
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540


class CredentialsRejectedError(PublishError):
    """GitHub answered 401, or the key cannot be used to sign at all: the held id and key are not
    ones that can work."""


@dataclass(frozen=True)
class AppConfig:
    """The App's settings. With a `function`, tokens come from it and no key or id is held."""

    app_id: str
    key_file: Path
    api: str = DEFAULT_API
    function: str | None = None


def app_configured(env: Mapping[str, str] | None = None) -> bool:
    """Whether any setting that names a GitHub App is there, complete or not."""
    env = os.environ if env is None else env
    names = (FUNCTION_VARIABLE, APP_ID_VARIABLE, KEY_FILE_VARIABLE)
    return any(env.get(name, "").strip() for name in names)


def configuration(env: Mapping[str, str] | None = None) -> AppConfig:
    """The App's settings from the environment, or a refusal that says what to set."""
    env = os.environ if env is None else env
    function = env.get(FUNCTION_VARIABLE, "").strip()
    app_id = env.get(APP_ID_VARIABLE, "").strip()
    key_file = env.get(KEY_FILE_VARIABLE, "").strip()
    if not function and (not app_id or not key_file):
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
    if function:
        return AppConfig("", NO_KEY, api, function)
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
        raise CredentialsRejectedError(
            f"{KEY_FILE_VARIABLE} does not hold an unencrypted PEM private key"
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise CredentialsRejectedError(f"{KEY_FILE_VARIABLE} does not hold an RSA private key")
    issued = int(time.time() if now is None else now)
    claims = {
        "iat": issued - JWT_BACKDATE_SECONDS,
        "exp": issued + JWT_LIFETIME_SECONDS,
        "iss": app_id,
    }
    signing = _segment({"alg": "RS256", "typ": "JWT"}) + b"." + _segment(claims)
    signature = key.sign(signing, padding.PKCS1v15(), hashes.SHA256())
    return (signing + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()

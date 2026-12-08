"""The one place a test environment that could reach AWS is built, and it cannot.

Every command that might call AWS (the relay-cloud command, tofu, boto3) runs with a temporary
HOME, an AWS config and credentials file written here, a profile from those files, no instance
metadata, dummy keys, and an endpoint on 127.0.0.1. `assert_sandboxed` checks all of it.
"""

import ipaddress
import os
import pwd
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import ci_provider_mirror
from github_stand_in import shared_github

PROFILE = "stand-in"
REGION = "us-west-2"
FORBIDDEN = ("AWS_ENDPOINT_URL", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
SHARED = Path(tempfile.gettempdir()) / "relay-cloud-tests"
MIRROR = "RELAY_TEST_PROVIDER_MIRROR"
PROVIDER_KEY = "sk-test-0123456789abcdefghijklmnopqrstuvwxyz"


def require_loopback(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    assert parts.scheme == "http", f"{endpoint} is not plain http"
    assert parts.hostname is not None, endpoint
    assert ipaddress.ip_address(parts.hostname).is_loopback, f"{endpoint} is not a loopback address"
    assert parts.port, f"{endpoint} has no port"
    return endpoint


@dataclass(frozen=True)
class Sandbox:
    home: Path
    endpoint: str
    env: dict[str, str]

    @property
    def credentials(self) -> Path:
        return self.home / ".aws" / "credentials"

    def use_keys(self, key: str, secret: str, token: str | None = None) -> None:
        lines = [f"[{PROFILE}]", f"aws_access_key_id = {key}", f"aws_secret_access_key = {secret}"]
        if token:
            lines.append(f"aws_session_token = {token}")
        self.credentials.write_text("\n".join(lines) + "\n")
        self.credentials.chmod(0o600)


def assert_sandboxed(sandbox: Sandbox) -> None:
    require_loopback(sandbox.endpoint)
    env = sandbox.env
    assert Path(env["HOME"]) == sandbox.home
    assert sandbox.home != Path(pwd.getpwuid(os.getuid()).pw_dir), "HOME is the real home"
    temporary = Path(tempfile.gettempdir()).resolve()
    assert sandbox.home.resolve().is_relative_to(temporary), "HOME is not a temporary directory"
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        assert Path(env[name]).is_relative_to(sandbox.home), f"{name} is outside the temporary HOME"
    assert env["AWS_PROFILE"] == PROFILE
    assert env["AWS_EC2_METADATA_DISABLED"] == "true"
    assert not [name for name in FORBIDDEN if name in env], (
        "a credential or endpoint variable leaked"
    )
    assert not any(name.startswith("AWS_ENDPOINT_URL") for name in env)
    config = Path(env["AWS_CONFIG_FILE"]).read_text()
    assert f"[profile {PROFILE}]" in config
    assert "endpoint_url" not in config
    assert Path(env["AWS_SHARED_CREDENTIALS_FILE"]).read_text().count(f"[{PROFILE}]") == 1


def install_mirror(home: Path) -> None:
    """With RELAY_TEST_PROVIDER_MIRROR set, tofu and terraform install providers from that
    directory and from nowhere else; a directory that holds no mirror is an error, not a
    fallback to the registry."""
    named = os.environ.get(MIRROR)
    if not named:
        return
    mirror = Path(named)
    if not any((mirror / host).is_dir() for host in ci_provider_mirror.HOSTS.values()):
        raise RuntimeError(f"{MIRROR} is {named}, which holds no provider mirror")
    for name in (".tofurc", ".terraformrc"):
        (home / name).write_text(ci_provider_mirror.config(mirror))
        (home / name).chmod(0o444)


def make_sandbox(home: Path, endpoint: str) -> Sandbox:
    require_loopback(endpoint)
    (home / ".aws").mkdir(parents=True)
    config = home / ".aws" / "config"
    config.write_text(f"[profile {PROFILE}]\nregion = {REGION}\n")
    install_mirror(home)
    shared = SHARED
    plugins = os.environ.get("RELAY_TEST_PLUGINS", "plugins")
    for name in (plugins, "npm", "uv"):
        (shared / name).mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "AWS_CONFIG_FILE": str(config),
        "AWS_SHARED_CREDENTIALS_FILE": str(home / ".aws" / "credentials"),
        "AWS_PROFILE": PROFILE,
        "AWS_EC2_METADATA_DISABLED": "true",
        "TF_PLUGIN_CACHE_DIR": str(shared / plugins),
        "NPM_CONFIG_CACHE": str(shared / "npm"),
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", str(shared / "uv")),
        "LANG": "C.UTF-8",
        "RELAY_TEST_GITHUB": shared_github().endpoint,
        "RELAY_TEST_KEY_ENV": "RELAY_TEST_PROVIDER_KEY",
        "RELAY_TEST_PROVIDER_KEY": PROVIDER_KEY,
        "RELAY_TEST_GITHUB_APP": "skip",
    }
    sandbox = Sandbox(home, endpoint, env)
    sandbox.use_keys("testing", "testing")
    assert_sandboxed(sandbox)
    return sandbox

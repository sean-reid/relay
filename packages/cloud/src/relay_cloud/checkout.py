"""The relay checkout the command runs from: the infra and the scripts it drives live in it."""

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from relay_cloud import ancestry, build, module_digest, release
from relay_cloud.aws import without_aws
from relay_cloud.errors import CloudError
from relay_cloud.source import Source
from relay_domain.commandline import relay_command

MARKERS = (
    "infra/platform/versions.tf",
    "infra/relay/versions.tf",
    "infra/bootstrap/versions.tf",
    "scripts/package-api.sh",
)


class Checkout(Source):
    programs = ("tofu", "node", "npm", "zip", "git", "uv")

    def files(self, relative: str, env: Mapping[str, str] | None = None) -> list[Path]:
        return tracked(self.root, relative, env)

    def head(self, env: Mapping[str, str]) -> str:
        return release.head(self.root, env)

    def require_clean(self, env: Mapping[str, str]) -> None:
        require_clean(self.root, env)

    def relation(self, env: Mapping[str, str], installed: str, head: str) -> str:
        return ancestry.relation(self.root, env, installed, head)

    def fetch_command(self, env: Mapping[str, str]) -> str:
        return "git fetch --unshallow" if ancestry.is_shallow(self.root, env) else "git fetch"

    def module_digest(self, env: Mapping[str, str]) -> str:
        return module_digest.of(self.root, env)

    def require_published(self, sha: str, api: str) -> None:
        release.require_on_main(sha, api)

    def version(self, env: Mapping[str, str]) -> str | None:
        """The version in version.txt, marked with the commit when that is not its release."""
        try:
            number = (self.root / "version.txt").read_text("utf-8").strip()
            tags = subprocess.run(
                ["git", "-C", str(self.root), "tag", "--points-at", "HEAD"],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
                env=_env(env),
            ).stdout.split()
            return number if f"v{number}" in tags else f"{number}+g{self.head(env)[:12]}"
        except (OSError, subprocess.SubprocessError, CloudError):
            return None

    def dashboard(self, env: Mapping[str, str], *, reuse: bool = False) -> Path:
        return build.dashboard_from_source(self.root, env, reuse=reuse)


def find() -> Checkout:
    root = Path(__file__).resolve().parents[4]
    if not all((root / marker).is_file() for marker in MARKERS):
        raise CloudError(
            "I found neither a relay checkout nor an installed release's deploy files, so I "
            f"can't run `{relay_command('cloud')}` commands. Install a relay release again."
        )
    return Checkout(root)


def _env(env: Mapping[str, str] | None) -> dict[str, str]:
    return without_aws(os.environ if env is None else env)


def require_clean(root: Path, env: Mapping[str, str] | None = None) -> None:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            env=_env(env),
        )
    except (OSError, subprocess.SubprocessError):
        raise CloudError(
            f"{root} is not a git checkout I can read. Clone the repository and run me from there."
        ) from None
    if done.stdout.strip():
        raise CloudError(
            f"{root} has uncommitted changes to tracked files, so what I build would not be a "
            "release anyone can name. Commit or discard them and run me again."
        )


def tracked(root: Path, relative: str, env: Mapping[str, str] | None = None) -> list[Path]:
    """The files git tracks under a directory, as paths from the root."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", relative],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            env=_env(env),
        )
    except (OSError, subprocess.SubprocessError):
        raise CloudError(f"I couldn't list the files git tracks in {root}.") from None
    return [Path(name) for name in done.stdout.split("\0") if name]
